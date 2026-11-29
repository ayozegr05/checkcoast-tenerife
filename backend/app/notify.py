"""Notificaciones push vía Expo Push Service.

Push por HECHO, no por delta de estado: cada mensaje dice QUIÉN hizo
QUÉ ("Sanidad prohíbe" ≠ "playa cerrada") y va al canal que le
corresponde. Tres canales Android — el usuario silencia el que no
quiera desde los ajustes del sistema, sin preferencias en servidor:

- cierres  — estado físico corroborado: cerrada / reabierta
- registro — actos de Sanidad: prohibiciones, avisos, levantamientos
- noticias — prensa sobre playa ya cerrada u otros hechos que no
             cambian el estado (sagas, cierres definitivos)

Los tokens que Expo marca como DeviceNotRegistered se purgan para no
acumular dispositivos muertos.
"""

import re
from datetime import UTC, datetime, timedelta

import requests
from sqlalchemy.orm import Session

from app.models import Beach, BeachState, BeachStatus, DeviceToken
from app.news_zones import zone_display_name

EXPO_PUSH_URL = "https://exp.host/--/api/v2/push/send"

CHANNEL_CIERRES = "cierres"
CHANNEL_REGISTRO = "registro"
CHANNEL_NOTICIAS = "noticias"

# Texto del acto oficial que el semáforo acaba de registrar — el acta
# dice "prohíbe", nunca "cierra" (la valla es cosa del ayuntamiento)
_STATE_BODY = {
    BeachState.closed: "Sanidad prohíbe el baño · {muni}",
    BeachState.warning: "Aviso oficial activo · {muni}",
    BeachState.open: "Prohibición levantada · {muni}",
}


# Preposiciones/artículos que no van en mayúscula en medio del nombre
# ("Playa de las Teresitas", no "Playa De Las Teresitas")
_LOWERCASE_WORDS = {"de", "del", "la", "las", "el", "los", "en", "y"}


def _display_name(beach: Beach) -> str:
    """'PLAYA JARDIN PM4' -> 'Playa Jardín · Punta Brava'.

    El sufijo de punto de muestreo (PM1, PM3…) es jerga de Sanidad —
    al bañista le basta el nombre de la playa. Si la cala está en el
    mapa de zonas se añade '· zona' para desambiguar playas multi-PM.
    """
    name = re.sub(r"\s+PM\d+\s*$", "", beach.name).title()
    name = " ".join(
        w if i == 0 or w.lower() not in _LOWERCASE_WORDS else w.lower()
        for i, w in enumerate(name.split())
    )
    zone = zone_display_name(beach)
    return name if zone is None else f"{name} · {zone}"


_PRESS_LABEL = {
    "closure": "Cierre de baño",
    "warning": "Aviso en la playa",
    "reopening": "Reapertura",
}


def _send(db: Session, tokens: list[str], messages: list[dict]) -> int:
    """POST al Expo Push Service + poda de tokens muertos. Devuelve los
    mensajes aceptados. Los errores de red se loguean, no se propagan:
    una notificación fallida no debe romper la ingesta ni la API."""
    try:
        resp = requests.post(EXPO_PUSH_URL, json=messages, timeout=15)
        resp.raise_for_status()
        tickets = resp.json().get("data", [])
    except Exception as e:
        # Red caída, 502 con HTML (json() revienta)... el push se
        # reintenta en la próxima pasada vía push_pending — aquí solo
        # se loguea y se sigue con el resto de playas
        print(f"[push] error enviando: {e}")
        return 0

    # Poda de tokens que Expo reporta como dados de baja
    dead = [
        token
        for token, ticket in zip(tokens, tickets)
        if ticket.get("details", {}).get("error") == "DeviceNotRegistered"
    ]
    if dead:
        db.query(DeviceToken).filter(DeviceToken.token.in_(dead)).delete(
            synchronize_session=False
        )
        db.commit()
    return len(messages) - len(dead)


def _messages(
    db: Session, beach: Beach, body: str, channel: str
) -> tuple[list[str], list[dict]]:
    tokens = [t for (t,) in db.query(DeviceToken.token).all()]
    muni = beach.municipality or "Tenerife"
    return tokens, [
        {
            "to": token,
            "title": _display_name(beach),
            "body": body.format(muni=muni),
            "data": {"beach_id": beach.id},
            "sound": "default",
            "channelId": channel,
        }
        for token in tokens
    ]


# Guarda antiparpadeo: el semáforo de Náyade a veces oscila
# open→closed→open en la misma hora (9-oct-2026). Un estado que YA
# se reportó para la playa en <24h no es un hecho nuevo, es ruido
_FLAP_HOURS = 24


def _is_flap(db: Session, beach: Beach, state: BeachState) -> bool:
    """¿Este estado ya se reportó para la playa en las últimas 24h?

    La fila del flip actual ya está persistida cuando se llama — si
    hay otra anterior con el mismo valor, el semáforo está parpadeando.
    """
    return (
        db.query(BeachStatus.id)
        .filter(
            BeachStatus.beach_id == beach.id,
            BeachStatus.status == state,
            BeachStatus.reported_at
            >= datetime.now(UTC) - timedelta(hours=_FLAP_HOURS),
        )
        .count()
        > 1
    )


def notify_beach_status(
    db: Session,
    beach: Beach,
    state: BeachState,
    not_enforced: bool = False,
) -> int:
    """Push a todos los dispositivos registrados al cambiar el estado
    oficial de una playa. El acto de Sanidad va al canal `registro`."""
    if _is_flap(db, beach, state):
        return 0
    # Cierre de papel levantado: "reapertura" afirmaría un cierre
    # físico que la prensa dice que nunca se ejecutó
    if state is BeachState.open and not_enforced:
        body = (
            "Prohibición levantada — el ayuntamiento nunca la cerró · {muni}"
        )
    else:
        body = _STATE_BODY[state]
    tokens, messages = _messages(db, beach, body, CHANNEL_REGISTRO)
    return _send(db, tokens, messages) if tokens else 0


# Cuando muchas playas cambian en la misma pasada (temporal de levante,
# vertido grande) un push por playa es un bombardeo: a partir de
# _AGG_MIN cambios del mismo tipo se manda UN resumen agregado
_AGG_MIN = 4
_AGG_LIST_MAX = 5

_AGG_LABEL = {
    BeachState.closed: "prohibiciones de baño",
    BeachState.warning: "avisos oficiales",
    BeachState.open: "prohibiciones levantadas",
}


def _batch_body(beaches: list[Beach]) -> str:
    names = [_display_name(b) for b in beaches]
    body = ", ".join(names[:_AGG_LIST_MAX])
    extra = len(names) - _AGG_LIST_MAX
    return f"{body} y {extra} más" if extra > 0 else body


def notify_beach_states(
    db: Session,
    changes: list[tuple[Beach, BeachState]],
    not_enforced_ids: set[int] | None = None,
) -> int:
    """Push de una pasada de cambios oficiales. ≤3 playas del mismo
    tipo → push individual por playa; ≥4 → un único push agregado
    ("5 prohibiciones de baño · Playa X, Playa Y…") por tipo.
    Los estados que parpadearon en <24h no notifican."""
    groups: dict[BeachState, list[Beach]] = {}
    for beach, state in changes:
        groups.setdefault(state, []).append(beach)

    sent = 0
    for state, beaches in groups.items():
        # Fuera los parpadeos antes de decidir individual vs agregado
        beaches = [b for b in beaches if not _is_flap(db, b, state)]
        if not beaches:
            continue
        if len(beaches) < _AGG_MIN:
            for b in beaches:
                sent += notify_beach_status(
                    db,
                    b,
                    state,
                    not_enforced=bool(
                        not_enforced_ids and b.id in not_enforced_ids
                    ),
                )
            continue
        tokens = [t for (t,) in db.query(DeviceToken.token).all()]
        if not tokens:
            continue
        body = _batch_body(beaches)
        messages = [
            {
                "to": token,
                "title": f"{len(beaches)} {_AGG_LABEL[state]}",
                "body": body,
                "data": {"kind": "batch", "state": state.value},
                "sound": "default",
                "channelId": CHANNEL_REGISTRO,
            }
            for token in tokens
        ]
        sent += _send(db, tokens, messages)
    return sent


def notify_press_event(
    db: Session, beach: Beach, event_type: str, already_closed: bool = False
) -> int:
    """Push de un hecho documentado por prensa.

    Canal según lo que el hecho cambia: un cierre sobre playa abierta
    va a `cierres` (accionable); el mismo hecho sobre playa ya cerrada
    (oficial o prensa) o marcado como no ejecutado va a `noticias`
    (contexto de la saga, no cambio de estado). La etiqueta
    "· según prensa" separa contexto de dato oficial como en la app.
    """
    label = _PRESS_LABEL.get(event_type)
    if label is None:
        return 0
    if event_type in ("closure", "reopening"):
        channel = CHANNEL_NOTICIAS if already_closed else CHANNEL_CIERRES
    else:
        channel = CHANNEL_REGISTRO
    tokens, messages = _messages(
        db, beach, f"{label} · {{muni}} · según prensa", channel
    )
    return _send(db, tokens, messages) if tokens else 0
