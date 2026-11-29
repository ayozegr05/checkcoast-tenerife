"""Eventos reconstruidos: episodios de prohibición/cierre que existen
en los datos pero que Náyade no registró como incidencia formal.

Tres fuentes se cruzan por playa:

- Ventanas de analítica: rachas de mediciones con evaluación
  "prohibido" — la prohibición empieza en la primera muestra mala y
  termina en la primera apta posterior. Si ya hay una incidencia
  oficial solapada se descarta (no duplicar).
- Prensa: noticias `closure` casadas a la playa. Las que caen dentro
  de la ventana ampliada de una prohibición por analítica la
  corroboran (misma entrada, doble sello); las que caen dentro de una
  incidencia oficial se ignoran; el resto genera evento propio
  agrupado en clústeres temporales.
- Reaperturas de prensa: nunca generan evento propio — corroboran la
  ventana en la que caen o cierran el clúster de cierres anterior.

Todo es sintético y de solo lectura: nunca escribe en
`beach_incidents` ni alimenta el estado oficial.
"""

from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import cast

from app.models import Beach
from app.names import ARENAL_BASES, PM_SUFFIX, normalize_beach_name
from app.news_zones import named_zones
from app.queries import (
    _CAUSE_RANK,
    _STRUCTURAL_CAUSES,
    _short_cause,
    _voting_type,
    is_sea_state_cause,
    is_ungraded_note,
)

# La prensa puede adelantarse a Náyade (cierre municipal no publicado)
# o contar la reapertura semanas después — ventana amplia a ambos lados
PRESS_FUZZ_BEFORE = timedelta(days=14)
PRESS_FUZZ_AFTER = timedelta(days=30)
# Cierres de prensa separados por más de este hueco son episodios
# distintos (Jardín acumula décadas de noticias)
PRESS_CLUSTER_GAP = timedelta(days=45)
# Mismo umbral que PRESS_ALERT_MAX_AGE en /alerts: un cierre de prensa
# sin reapertura ni mención reciente no se muestra como "activo"
PRESS_STALE = timedelta(days=21)
# Y la misma escala por tipo que /alerts: una señal débil ('warning')
# se da por muerta antes — sustos transitorios, no hechos confirmados
PRESS_WARN_STALE = timedelta(days=14)
# Techo de la exención estructural: una obra viva aguanta silencios
# de meses sin cobertura (nadie repite la misma noticia mientras
# dura), pero un hueco >6 meses es indistinguible de una reapertura
# que nadie cubrió — el episodio se da por terminado en su última
# mención y la siguiente ola abre uno nuevo (Gaviotas: el
# desprendimiento puntual de jul-2025 ≠ las obras de jun-2026)
STRUCT_STALE = timedelta(days=180)
# Una pieza retrospectiva sobre un episodio ya reabierto sale en los
# días siguientes a la reapertura (resúmenes, análisis); un cierre
# real "de nuevo" puede llegar con 1 solo medio — pasada esta ventana
# se respeta siempre como episodio nuevo aunque sea minoritario
RETRO_WINDOW = timedelta(days=7)
# Hueco máximo entre actas oficiales consecutivas para considerarlas
# UNA clausura continua: un silencio largo sin reapertura es una
# reapertura no cubierta (Gaviotas), no continuidad
ACTA_FUSE_GAP = timedelta(days=10)
# Sin reapertura ni muestra apta, el "fin" de un cierre de prensa es
# incierto: usamos la última mención y lo declaramos en el texto
# Hueco entre muestras dentro de una racha de prohibido: Náyade deja
# de muestrear gran parte de la isla fuera de temporada (~36/mes vs
# ~120 en verano) — un hueco largo se anota en el episodio porque el
# cierre pudo interrumpirse sin muestra que lo acredite
SAMPLE_GAP_NOTE = timedelta(days=45)


@dataclass
class SynthEvent:
    """Episodio reconstruido de una playa."""

    kind: str  # siempre "closure"
    opened_at: date
    closed_at: date | None
    via: str  # "measurement" | "press"
    press_confirmed: bool = False
    press_count: int = 0
    end_estimated: bool = False  # closed_at es la última mención
    sources: list[str] = field(default_factory=list)
    # Último cierre de prensa del clúster: una reapertura solo cierra
    # el episodio si se publica después (las del LLM a veces son
    # "agilizan las obras" mal clasificadas)
    last_closure: date | None = None
    # Reaperturas anunciadas en prensa dentro de la ventana. La última
    # posterior a la última muestra mala es el cierre real (Náyade
    # muestrea cada ~14d y puede tardar meses en publicar la apta);
    # una reapertura anterior a una mala posterior quedó desmentida
    # por el laboratorio y solo se anota
    press_reopening: date | None = None  # última reapertura en ventana
    reopenings_in_window: list[date] = field(default_factory=list)
    end_from_press: bool = False
    # Inicio real según el texto de la noticia ("cerrada desde julio
    # de 2024" → "2024-07"), cuando adelanta a la fecha de publicación
    closed_since: str | None = None
    # Causas crudas de los titulares del clúster — la dominante decide
    # si el episodio es estructural (no caduca por silencio de prensa)
    causes: list[str] = field(default_factory=list)
    # Primera fecha de cobertura del clúster (primer titular) — opened_at
    # puede retroceder más allá por closed_since; necesario para recalcular
    # el inicio cuando gana un closed_since más preciso del mismo año
    first_pub: date | None = None
    # Noticias que forman el episodio — la ficha las despliega como
    # evidencia bajo la fila del historial ("Ver titulares")
    press_items: list = field(default_factory=list)
    # Huecos >SAMPLE_GAP_NOTE entre muestras dentro de la ventana de
    # analítica (parada invernal): el episodio pudo interrumpirse sin
    # muestra que lo acredite — se declara en las observaciones
    sample_gaps: list[tuple[date, date]] = field(default_factory=list)


def _bad(m) -> bool:
    return bool(m.evaluation and "prohib" in m.evaluation.lower())


def _closed_since_date(raw: str | None) -> date | None:
    """ISO parcial ("2024", "2024-07", "2024-07-15") → la fecha más
    temprana compatible. None si falta o está mal formada."""
    if not raw:
        return None
    try:
        parts = [int(p) for p in raw.split("-")]
        if len(parts) == 1:
            return date(parts[0], 1, 1)
        if len(parts) == 2:
            return date(parts[0], parts[1], 1)
        return date(parts[0], parts[1], parts[2])
    except (TypeError, ValueError):
        return None


def _min_closed_since(vals) -> str | None:
    """El inicio real más antiguo afirmado por las fuentes; a igual año
    gana el más preciso ("2024-07" informa más que "2024") y a igual
    precisión la fecha más antigua — sin el tercer criterio, `min`
    devolvía el PRIMER valor en orden de filas (el más reciente, ya
    que llegan DESC): Jardín oct-2026 afirmaba "desde el 07/10"
    teniendo "2026-09-29" en el pool."""
    vals = [v for v in vals if v]
    return min(vals, key=lambda v: (v[:4], -len(v), v), default=None)


def _corroborated_closed_since(items) -> str | None:
    """closed_since del episodio: el más antiguo afirmado por >=2
    medios distintos. Un solo titular no puede retrotraer el inicio
    cuando el resto del episodio afirma otra fecha (Gaviotas: "desde
    jun-2024" lo decía UN medio — extracción errónea — contra 6 que
    afirmaban jun-2026). Si ningún valor está corroborado se mantiene
    el mínimo a secas: mejor un dato dudoso que ninguno."""
    claims: dict[str, set[str]] = {}
    for n in items:
        cs = getattr(n, "closed_since", None)
        if cs:
            claims.setdefault(cs, set()).add(getattr(n, "source", "") or "")
    multi = [v for v, srcs in claims.items() if len(srcs) >= 2]
    if multi:
        return _min_closed_since(multi)
    return _min_closed_since(claims)


# Una noticia de cierre es TESTIGO de su día: si se publicó antes del
# registro oficial, la playa ya estaba cerrada esa fecha (lag
# administrativo — Los Cristianos cerró un viernes por la tarde y la
# acta de Sanidad cayó el lunes). Pero un solo medio no documenta
# semanas de lag: la ventana de testigo es corta
WITNESS_LAG = timedelta(days=14)
# Un closed_since es "contemporáneo" cuando el inicio que afirma cae
# dentro de la semana previa a publicarse: el artículo relata el
# suceso vigente. Más atrás es una pieza retrospectiva — solo la
# documenta la corroboración (>=2 medios afirman el mismo valor):
# la orden de cierre de Jardín del 22/06/2026 nunca llegó a
# ejecutarse y contarla un mes después como "cerrada desde junio"
# fabricaría un episodio que no existió
CS_CONTEMPORARY = timedelta(days=7)


def documented_start_candidates(items, opened: date) -> list[date]:
    """Inicios anteriores a `opened` con evidencia de prensa fiable,
    ordenados de menor a mayor.

    Cada ítem 'closure' aporta:
    - su closed_since, si es contemporáneo a la pub o está afirmado
      por >=2 medios distintos;
    - su fecha de publicación, como testigo del cierre ese día:
      a <=CS_CONTEMPORARY del registro basta un solo medio (lag
      administrativo típico — Los Cristianos cerró un viernes por la
      tarde y la acta cayó el lunes); más atrás y hasta WITNESS_LAG
      hacen falta >=2 medios, porque un titular aislado a semanas del
      acta puede no ser de ESTA playa (Canarias en Pleno 28/07/2026
      citaba "Agua de Jardín" y Jardín seguía abierta).

    Un ítem cuyo closed_since es retrospectivo SIN corroboración no
    aporta nada — ni su afirmación ni su fecha: el "sigue cerrada"
    de una pieza histórica de un solo medio no es un testigo.
    """
    claims: dict[str, set[str]] = {}
    for n in items:
        cs = getattr(n, "closed_since", None)
        if cs:
            claims.setdefault(cs, set()).add(getattr(n, "source", "") or "")
    corroborated = {v for v, srcs in claims.items() if len(srcs) >= 2}
    out: set[date] = set()
    witnesses: list[tuple[date, str]] = []
    for n in items:
        if _voting_type(n) != "closure":
            continue
        pub = getattr(n, "published_at", None)
        if not pub:
            continue
        pub_d = pub.date()
        cs_raw = getattr(n, "closed_since", None)
        cs_d = _closed_since_date(cs_raw)
        if (
            cs_d is not None
            and cs_d < pub_d - CS_CONTEMPORARY
            and cs_raw not in corroborated
        ):
            continue
        if cs_d is not None and cs_d < opened:
            out.add(cs_d)
        if pub_d < opened and opened - pub_d <= WITNESS_LAG:
            witnesses.append((pub_d, getattr(n, "source", "") or ""))
    plural = len({s for _, s in witnesses}) >= 2
    for pub_d, _ in witnesses:
        if opened - pub_d <= CS_CONTEMPORARY or plural:
            out.add(pub_d)
    return sorted(out)


# Búsqueda del cierre físico posterior al inicio del acta: el bando
# sale 1–2 días después de que Náyade abra el expediente — miramos
# publicaciones hasta ~10 d tras el fin declarado
PHYS_START_LOOKAHEAD = timedelta(days=10)
# La reapertura física puede documentarse unos días después de que el
# acta cierre su expediente — ventana algo más larga
PHYS_END_LOOKAHEAD = timedelta(days=15)


def physical_closure_span(
    items, opened: date, closed: date | None, prev_end: date | None,
    reopen_days: set[date], today: date,
) -> tuple[date, date | None] | None:
    """Span físico del episodio según la prensa, para un acta oficial.

    El registro de Sanidad corre ~1-2 días por delante de la valla en
    toda la isla (fecha desde la muestra; el cierre físico llega con
    el bando). Este span calcula las fechas de la arena:

    - Inicio: primer día de cierre documentado — testigo (un ítem
      'closure' publicado) o afirmación fiable (closed_since
      contemporáneo/corroborado, misma regla que
      `documented_start_candidates`) — que caiga DESPUÉS del fin del
      episodio anterior (`prev_end`) y nunca en un día de reapertura
      documentada: ese «cierra» narra la cola del episodio previo,
      no el inicio de este (Jardín oct-2026: los titulares del
      30-sep/1-oct pertenecen al 3er cierre; el 4º cerró el 7).
    - Fin: primera reapertura documentada después de ese inicio
      (≤ PHYS_END_LOOKAHEAD tras el fin del acta). Sin reapertura
      documentada el fin físico queda sin confirmar (None) — la fila
      conserva el fin del acta.

    Los ítems con `closure_not_enforced` nunca cuentan: afirman lo
    contrario (cierre declarado, playa abierta). Devuelve
    (start, end|None) o None si no hay evidencia física.
    """
    ev_items = [
        n for n in items if not getattr(n, "closure_not_enforced", False)
    ]
    horizon = closed or today
    # Candidatos retrospectivos (testigos/afirmaciones de inicios
    # anteriores al acta): un día de reapertura documentada los
    # invalida — ese «cierra» narra la cola del episodio previo
    cands = {
        c
        for c in documented_start_candidates(ev_items, opened)
        if (prev_end is None or c > prev_end) and c not in reopen_days
    }
    # Publicaciones de cierre posteriores al inicio del acta: son la
    # ejecución física de ESTE episodio — incluso en día de
    # reapertura documentada (Jardín 7-oct: reabrió por la mañana y
    # el bando del 4º cierre cayó por la tarde — mismo día, dos
    # hechos reales)
    for n in ev_items:
        if _voting_type(n) != "closure":
            continue
        pub = getattr(n, "published_at", None)
        if (
            pub
            and opened <= pub.date() <= horizon + PHYS_START_LOOKAHEAD
            and (prev_end is None or pub.date() > prev_end)
        ):
            cands.add(pub.date())
    if not cands:
        return None
    start = min(cands)
    end = min(
        (
            n.published_at.date()
            for n in ev_items
            if _voting_type(n) in ("reopening", "resolved")
            and n.published_at
            and start < n.published_at.date() <= horizon + PHYS_END_LOOKAHEAD
        ),
        default=None,
    )
    return (start, end)


def _is_structural(ev: "SynthEvent") -> bool:
    """El episodio es por causa estructural (desprendimientos, obras):
    no se resuelve solo — sin reapertura explícita sigue vigente aunque
    la prensa calle (misma regla que /alerts: Benijo ~2 años).

    La decide la causa DOMINANTE del clúster — la misma votación que la
    causa mostrada y que _press_cause en /alerts — no "cualquiera": un
    titular minoritario que mencione obras de pasada (Candelaria:
    "materiales de obra" en un vertido) no vuelve eterno el episodio."""
    cats = [c for c in (_short_cause(x) for x in ev.causes) if c]
    if not cats:
        return False
    return Counter(cats).most_common(1)[0][0] in _STRUCTURAL_CAUSES


def _press_stale_for(voting_type: str | None) -> timedelta:
    """Ventana de silencio por tipo de voto: las señales débiles
    ('warning') se dan por muertas antes — misma escala que /alerts
    (PRESS_WARN_MAX_AGE vs PRESS_ALERT_MAX_AGE)."""
    return PRESS_WARN_STALE if voting_type == "warning" else PRESS_STALE


def _ev_stale(ev: "SynthEvent") -> timedelta:
    """Ventana de silencio del episodio: estructural aguanta
    STRUCT_STALE; si la última evidencia que votó fue un warning
    débil, la ventana corta; resto, la larga."""
    if _is_structural(ev):
        return STRUCT_STALE
    latest = max(
        (
            n
            for n in ev.press_items
            if _voting_type(n)
            in ("closure", "warning", "pollution", "reopening", "resolved")
        ),
        key=lambda n: n.published_at.date() if n.published_at else date.min,
        default=None,
    )
    return _press_stale_for(_voting_type(latest) if latest else "closure")


def _overlaps(
    a_start: date, a_end: date | None, b_start: date, b_end: date | None
) -> bool:
    a_e = a_end or date.max
    b_e = b_end or date.max
    return a_start <= b_e and b_start <= a_e


def _in_window(pub: date, start: date, end: date | None, today: date) -> bool:
    """Fecha de prensa dentro de la ventana ampliada del episodio."""
    return (
        start - PRESS_FUZZ_BEFORE <= pub <= (end or today) + PRESS_FUZZ_AFTER
    )


def synthesize_events(
    beach: Beach, today: date | None = None
) -> list[SynthEvent]:
    """Eventos reconstruidos de una playa (incidencias oficiales
    aparte — estas son las que faltan en Náyade)."""
    today = today or date.today()

    # 1. Ventanas de prohibición por analítica (rachas de "prohibido")
    # — guardando las fechas de las malas para anotar huecos de
    # muestreo dentro de cada ventana (parada invernal)
    ms = sorted(beach.measurements, key=lambda m: m.sampled_at)
    windows: list[tuple[date, date | None, list[date]]] = []
    run_start: date | None = None
    run_bad: list[date] = []
    for m in ms:
        if _bad(m):
            if run_start is None:
                run_start = m.sampled_at
            run_bad.append(m.sampled_at)
        elif run_start is not None:
            windows.append((run_start, m.sampled_at, run_bad))
            run_start = None
            run_bad = []
    if run_start is not None:
        windows.append((run_start, None, run_bad))  # prohibición viva

    # 2. Descartar ventanas ya cubiertas por incidencia oficial. Las
    # notas "Sin Calificar" no son incidencias reales (registro de
    # muestra sin evaluar) — no cubren ventanas ni tragan prensa:
    # Gaviotas se cerró por el municipio el 3-jun y Náyade solo anotó
    # "sin calificar" el 8-jun → el episodio es el cierre de prensa
    official = [
        (i.opened_at, i.closed_at)
        for i in beach.incidents
        if not is_ungraded_note(i.observations)
    ]
    events = [
        SynthEvent(
            kind="closure",
            opened_at=s,
            closed_at=e,
            via="measurement",
            sample_gaps=[
                (a, b) for a, b in zip(rb, rb[1:]) if b - a > SAMPLE_GAP_NOTE
            ],
        )
        for s, e, rb in windows
        if not any(_overlaps(s, e, o_s, o_e) for o_s, o_e in official)
    ]

    # 3-5. Prensa en orden CRONOLÓGICO, cierres y reaperturas
    # entremezclados: un cierre se suma al clúster vigente (hueco ≤45 d
    # entre menciones de cierre) o abre episodio nuevo; una reapertura
    # corrobora la ventana de analítica o la incidencia oficial en la
    # que cae y, si no cae en ninguna, cierra el clúster vigente y hace
    # de FRONTERA — los cierres posteriores son otro episodio aunque el
    # hueco sea <GAP (Jardín: reabrió de verdad el 14-ago y el 4-sep —
    # los cierres del 30-sep no son "el mismo cierre de agosto")
    items = sorted(
        (
            n
            for n in beach.news_items
            if n.relevant
            and n.published_at
            and n.event_type
            # Cierres preventivos por estado del mar (oleaje,
            # temporal) no generan episodios — no son problema de
            # agua/gestión, solo meteo
            and not is_sea_state_cause(n.cause)
        ),
        key=lambda n: cast(datetime, n.published_at),
    )

    def _add_press(ev: SynthEvent, n, pub: date) -> None:
        ev.press_count += 1
        ev.press_items.append(n)
        if n.source and n.source not in ev.sources:
            ev.sources.append(n.source)

    press_evs: list[SynthEvent] = []
    current: SynthEvent | None = None  # clúster de prensa abierto
    last_closed: SynthEvent | None = None  # para la "ola" de titulares
    boundary = False  # reapertura desde el último cierre
    # Medios que reportaron cierre cada día: un cierre post-reapertura
    # sin corroboración (1 medio, sin cuerpo verificado) suele ser una
    # retrospectiva del episodio resuelto, no un suceso nuevo
    outlets_by_day: dict[date, set] = {}
    for it0 in items:
        if _voting_type(it0) == "closure" and it0.published_at:
            outlets_by_day.setdefault(it0.published_at.date(), set()).add(
                it0.source or ""
            )
    for n in items:
        pub = cast(datetime, n.published_at).date()
        if _voting_type(n) == "closure":
            hit = next(
                (
                    ev
                    for ev in events
                    if _in_window(pub, ev.opened_at, ev.closed_at, today)
                ),
                None,
            )
            if hit is not None:
                hit.press_confirmed = True
                _add_press(hit, n, pub)
                continue
            # La noticia cubre una incidencia oficial: no duplicar.
            # Una incidencia la "cubre" solo si su fin no precede al
            # inicio que afirma el texto: closed_since EN o posterior
            # al closed_at oficial es un episodio NUEVO (Jardín PM4: la
            # incidencia cerró el 3-sep y la prensa del 30-sep grita
            # "cerrada desde el 29-sep", que es el cierre VIGENTE).
            # Igualdad incluida: el cierre que "empieza" el día que
            # acaba el acta es otro suceso (Jardín oct-2026: acta
            # 5→7-oct y prensa "cuarta vez" con closed_since 07/10)
            # Y un clúster de prensa vivo absorbe la mención aunque
            # caiga dentro del fuzz de una incidencia vieja — pero
            # solo si la mención seguiría al clúster (hueco ≤GAP desde
            # su última cobertura): una mención más lejana ya no se
            # sumaría a él — crearía episodio nuevo — y dentro de una
            # ventana oficial es cobertura de ESE episodio, no un
            # clúster propio (El Médano: prensa del 23-sep dentro de
            # la incidencia oficial 21→24-sep con un clúster de julio
            # aún vivo — son episodios distintos)
            cs_d = _closed_since_date(n.closed_since)
            live = (
                current is not None
                and current.closed_at is None
                and pub - (current.last_closure or current.opened_at)
                <= PRESS_CLUSTER_GAP
            )
            covered = any(
                _in_window(pub, o_s, o_e, today)
                and (o_e is None or cs_d is None or cs_d < o_e)
                for o_s, o_e in official
            )
            if covered and not live:
                continue
            # Retrospectiva: el titular sale DESPUÉS de la reapertura
            # pero relata el episodio ya resuelto. Lo delata su texto
            # (closed_since ≤ reapertura — estenerife: "amanecieron
            # cerradas este miércoles" publicado el viernes). Dentro de
            # la ventana retrospectiva un cierre sin closed_since solo
            # es episodio nuevo si varios medios lo cubrieron ese día:
            # una sola pieza de análisis no resucita lo cerrado. OJO:
            # body_verified aquí NO prueba suceso nuevo — solo dice que
            # la extracción leyó el cuerpo; la prueba es closed_since
            if boundary and last_closed is not None:
                retro_d = _closed_since_date(n.closed_since)
                is_new = (
                    retro_d is not None
                    and retro_d > (last_closed.closed_at or pub)
                ) or (
                    retro_d is None
                    and (
                        pub - (last_closed.closed_at or pub) > RETRO_WINDOW
                        or len(outlets_by_day.get(pub, set())) >= 2
                    )
                )
                if not is_new:
                    _add_press(last_closed, n, pub)
                    if n.cause:
                        last_closed.causes.append(n.cause)
                    continue
            # Un episodio ESTRUCTURAL abierto solo muere por reapertura
            # explícita (misma regla que la caducidad): si el clúster
            # vigente no se cerró, una mención de cierre a >GAP es la
            # misma obra que sigue sin terminar — Gaviotas siguió
            # cerrada de jun a sep sin noticias, y el titular del 14-sep
            # ("Costas autoriza obras para reabrir") es ese episodio,
            # no uno nuevo. Techo STRUCT_STALE: un silencio de >6 meses
            # ya no es "la misma obra" — es otra (el desprendimiento
            # puntual de jul-2025 no es la obra de jun-2026)
            if (
                current is None
                or boundary
                or (
                    pub - (current.last_closure or current.opened_at)
                    > PRESS_CLUSTER_GAP
                    and not (
                        current.closed_at is None
                        and _is_structural(current)
                        and pub - (current.last_closure or current.opened_at)
                        <= STRUCT_STALE
                    )
                )
            ):
                current = SynthEvent(
                    kind="closure",
                    opened_at=pub,
                    closed_at=None,
                    via="press",
                    press_confirmed=True,
                    first_pub=pub,
                )
                press_evs.append(current)
            boundary = False
            _add_press(current, n, pub)
            # El inicio real es el del closed_since ganador: el más
            # antiguo CORROBORADO por >=2 medios (un solo titular mal
            # extraído no retrotrae el episodio años atrás — Gaviotas
            # "desde jun-2024" vs los 6 medios que afirmaban jun-2026);
            # sin closed_since, la primera fecha de cobertura
            current.closed_since = _corroborated_closed_since(
                current.press_items
            )
            current.opened_at = min(
                current.first_pub or pub,
                _closed_since_date(current.closed_since) or date.max,
            )
            current.last_closure = max(current.last_closure or pub, pub)
            if n.cause:
                current.causes.append(n.cause)
        elif _voting_type(n) in ("reopening", "resolved"):
            # Toda reapertura (o 'resolved': episodio terminado sin
            # cierre ejecutado) marca frontera temporal: un cierre
            # posterior ya no es "la misma" cobertura aunque esta
            # reapertura resuelva una ventana oficial/analítica — salvo
            # que sea anterior a la última mención del clúster vigente
            # (noticia que relata una reapertura vieja en medio de la
            # cobertura del cierre)
            boundary = current is None or pub > (
                current.last_closure or current.opened_at
            )
            hit = next(
                (
                    ev
                    for ev in events
                    if ev.via == "measurement"
                    and _in_window(pub, ev.opened_at, ev.closed_at, today)
                ),
                None,
            )
            if hit is not None:
                # press_confirmed = "la prensa probó que hubo cierre" —
                # un 'resolved' afirma lo contrario: queda como
                # evidencia adjunta pero no escala el episodio a cierre
                if _voting_type(n) == "reopening":
                    hit.press_confirmed = True
                    hit.reopenings_in_window.append(pub)
                _add_press(hit, n, pub)
                continue
            # Una reapertura dentro de la ventana de una incidencia
            # oficial resuelve ESE episodio: no cierra el clúster de
            # prensa vigente (El Médano: la ola del 25/09 resolvía la
            # incidencia oficial 21→24-sep, no un cierre añejo) —
            # SALVO que el clúster abierto empezara al terminar el
            # acta: entonces la reapertura es suya (Jardín: acta
            # 30-sep→7-oct y la prensa documenta un 4.º cierre el
            # 7-oct que reabre el 9 — si la reapertura solo resolviera
            # la ventana oficial, el episodio del 7-oct quedaría
            # abierto para siempre)
            cover = [
                (o_s, o_e)
                for o_s, o_e in official
                if _in_window(pub, o_s, o_e, today)
            ]
            if cover:
                off_end = max(
                    (o_e for _s, o_e in cover if o_e is not None),
                    default=None,
                )
                last_c = None
                if current is not None and current.closed_at is None:
                    last_c = current.last_closure or current.opened_at
                if (
                    current is not None
                    and off_end is not None
                    and last_c is not None
                    and off_end <= last_c <= pub
                ):
                    current.closed_at = pub
                    _add_press(current, n, pub)
                    last_closed = current
                elif (
                    last_closed is not None
                    and last_closed.closed_at is not None
                    and pub - last_closed.closed_at <= RETRO_WINDOW
                ):
                    # La ola de reapertura del episodio recién cerrado
                    # también es suya, aunque caiga en la ventana del
                    # acta (Jardín: "reabre tras su CUARTO cierre" del
                    # 9-11 oct evidencia el episodio 7→9-oct, no la
                    # fila oficial 5→7-oct). Ventana corta: ola = días,
                    # una reapertura semanas después es otro suceso
                    _add_press(last_closed, n, pub)
                continue
            if (
                current is not None
                and current.closed_at is None
                and (current.last_closure or current.opened_at) <= pub
            ):
                current.closed_at = pub
                _add_press(current, n, pub)
                last_closed = current
            elif (
                last_closed is not None
                and last_closed.closed_at is not None
                and pub - last_closed.closed_at <= PRESS_CLUSTER_GAP
            ):
                # Misma ola de reapertura (varios medios, mismo suceso):
                # apoya al episodio ya cerrado, no es frontera nueva
                _add_press(last_closed, n, pub)

    # 5b. La última reapertura de prensa posterior a la última muestra
    # mala es el cierre real de la ventana (El Pris: reabierta 13-abr,
    # Náyade no publicó apta hasta el 25-may; La Pinta: reabierta 4-sep,
    # apta publicada el 16-sep). Si toda reapertura quedó desmentida por
    # una mala posterior, la ventana manda y solo se anota
    for ev in events:
        if ev.via != "measurement" or not ev.reopenings_in_window:
            continue
        last_bad = max(
            (
                m.sampled_at
                for m in ms
                if _bad(m)
                and ev.opened_at <= m.sampled_at <= (ev.closed_at or today)
            ),
            default=None,
        )
        candidates = [
            d
            for d in ev.reopenings_in_window
            if last_bad is None or d > last_bad
        ]
        ev.press_reopening = max(ev.reopenings_in_window)
        if candidates:
            ev.closed_at = max(candidates)
            ev.end_from_press = True

    # 6. Si el último cambio es un cierre y la cobertura sigue fresca
    # —o el episodio abierto es de causa estructural, que no caduca
    # por silencio (misma regla que /alerts)— la playa sigue cerrada
    # según prensa: los clústeres contiguos no separados por una
    # reapertura REAL se fusionan en un episodio continuo. La frontera
    # solo es real si la reapertura quedó corroborada — muestra apta
    # o incidencia oficial cerrada entre ella y el cierre siguiente,
    # o ≥2 medios distintos la recogieron (Jardín: apta el 17-ago tras
    # la reapertura del 14 → episodios distintos). Sin corroboración la
    # reapertura era ruido ("agilizan las obras" mal clasificadas) y el
    # episodio nunca se interrumpió (Benijo)
    # Frescura = última noticia que AFIRMA algo del estado, no
    # cualquier mención: las 'other'/'infra' no mantienen vivo un
    # cierre (obras del paseo de Olegario resucitaban un episodio
    # de contaminación de 16 meses atrás — mismo corte que /alerts)
    fresh = any(
        _voting_type(n)
        in ("closure", "warning", "pollution", "reopening", "resolved")
        and n.published_at is not None
        and n.published_at.date() >= today - _press_stale_for(_voting_type(n))
        for n in items
    )
    latest_change = next(
        (
            n
            for n in reversed(items)
            if _voting_type(n) in ("closure", "reopening", "resolved")
        ),
        None,
    )
    open_press = [ev for ev in press_evs if ev.closed_at is None]
    structural = any(_is_structural(ev) for ev in open_press)
    still_closed = (
        latest_change is not None
        and _voting_type(latest_change) == "closure"
        and bool(open_press)
        and (fresh or structural)
    )
    if still_closed:
        # Un clúster transitorio abierto tampoco puede absorber
        # episodios futuros: si lleva >PRESS_STALE sin mención se da
        # por terminado en su última mención (mismo criterio que el
        # caso frío). Sin esto un cierre viejo sin reapertura publicada
        # se fusiona con el episodio vivo y el "desde" miente años
        # atrás (Punta Larga: vertido ago-2021 ≠ socavación may-2026)
        latest_ev = max(press_evs, key=lambda e: e.opened_at)
        for ev in press_evs:
            if ev.closed_at is None:
                # El ÚLTIMO cierre estructural sin reapertura no caduca:
                # un acantilado no se arregla solo — misma regla que el
                # mapa (/alerts), que lo da por cerrado. Las olas
                # anteriores sí se cierran por silencio: hacen de
                # frontera con la siguiente (Gaviotas jul-2025 ≠ jun-2026)
                if ev is latest_ev and _is_structural(ev):
                    continue
                last = ev.last_closure or ev.opened_at
                stale = _ev_stale(ev)
                if today - last > stale:
                    ev.closed_at = last
                    ev.end_estimated = True

        def _reopen_confirmed(ev: SynthEvent, bound: date) -> bool:
            """La reapertura que cerró el episodio es real: hay prueba
            oficial (muestra apta o incidencia cerrada) entre ella y el
            siguiente cierre, o la cubrieron ≥2 medios distintos, o un
            medio solo pero con la extracción verificada contra el
            cuerpo del artículo (un titular ambiguo tipo "agilizan las
            obras" se desmonta leyendo el texto)."""
            if ev.closed_at is None:
                return False
            reopen_items = [
                i
                for i in ev.press_items
                if _voting_type(i) in ("reopening", "resolved")
            ]
            reopen_press = {i.source for i in reopen_items if i.source}
            return (
                len(reopen_press) >= 2
                or any(i.body_verified for i in reopen_items)
                or any(
                    not _bad(m) and ev.closed_at <= m.sampled_at <= bound
                    for m in ms
                )
                or any(
                    o_e is not None
                    and ev.closed_at - PRESS_FUZZ_BEFORE <= o_e <= bound
                    for _o_s, o_e in official
                )
            )

        ordered = sorted(press_evs, key=lambda e: e.opened_at)
        runs: list[list[SynthEvent]] = [[ordered[0]]]
        for prev, ev in zip(ordered, ordered[1:]):
            # end_estimated también es frontera: el episodio transitorio
            # murió por silencio, el siguiente clúster es otro suceso
            if prev.end_estimated or _reopen_confirmed(
                prev, ev.first_pub or ev.opened_at
            ):
                runs.append([ev])
            else:
                runs[-1].append(ev)
        merged_evs = []
        for run in runs:
            merged = SynthEvent(
                kind="closure",
                opened_at=date.max,  # se fija abajo desde closed_since
                closed_at=run[-1].closed_at,
                via="press",
                press_confirmed=True,
                press_count=sum(e.press_count for e in run),
                sources=sorted({s for e in run for s in e.sources}),
                closed_since=_corroborated_closed_since(
                    i for e in run for i in e.press_items
                ),
                end_estimated=run[-1].end_estimated,
                causes=[c for e in run for c in e.causes],
                first_pub=min(e.first_pub or e.opened_at for e in run),
                press_items=[i for e in run for i in e.press_items],
            )
            merged.opened_at = min(
                merged.first_pub or date.max,
                _closed_since_date(merged.closed_since) or date.max,
            )
            merged_evs.append(merged)
        events += merged_evs
    else:
        # Cierre de prensa frío sin reapertura: el fin es incierto —
        # usamos la última mención como cota y lo declaramos. La
        # estructural aguanta más silencio (la obra sigue sin que
        # nadie lo repita) pero tampoco indefinidamente — STRUCT_STALE
        for ev in open_press:
            last = ev.last_closure or ev.opened_at
            stale = _ev_stale(ev)
            if today - last > stale:
                ev.closed_at = last
                ev.end_estimated = True
        events += press_evs

    return sorted(events, key=lambda e: e.opened_at, reverse=True)


# ── Agrupación por episodio ──────────────────────────────────────────
# Una playa extensa tiene varios puntos de muestreo (PM1, PM4…): un
# mismo episodio real (vertido, analítica mala) aparece una vez por PM.
# Para la línea temporal y el ranking cuenta como UN incidente.

EPISODE_GAP = timedelta(days=14)


@dataclass
class Episode:
    """Una fila de línea temporal pre-agrupación."""

    beach_id: int
    base: str  # nombre de playa sin sufijo PMx
    municipality: str | None
    kind: str  # "closure" | "warning"
    start: date
    end: date | None
    via: str  # "official" | "measurement" | "press"
    ref_id: int  # id del BeachIncident oficial o negativo sintético
    obs: str | None
    # Solo en via="measurement": la prensa documentó cierre en su
    # ventana → el episodio escala a cierre corroborado; sin esa
    # corroboración es "agua no apta" y nunca cuenta como cierre
    press_confirmed: bool = False
    press_count: int = 0
    end_estimated: bool = False
    # Causa normalizada del episodio ("Contaminación",
    # "Desprendimientos"...) — la calcula quien lo construye
    cause: str | None = None
    # Inicio del último tramo de cierre dentro del episodio
    # fusionado — cuando el incidente oficial queda abierto meses
    # pero la prensa documenta cierres/reaperturas intermedios, el
    # tramo real del último cierre es lo que importa al bañista
    # (Jardín: incidente jun-oct, último tramo 7→9 oct)
    last_leg_start: date | None = None
    # Etiqueta PM del punto de muestreo ("PM4") — para mapear la
    # zona nombrada por la prensa al beach_id concreto
    pm_label: str | None = None
    # Token distintivo dentro del complejo: el sufijo de nombre
    # propio ("CHICA") si existe, si no el PM — dos calas pueden
    # compartir número de PM (Médano Chica/Leocadio, ambas PM1)
    zone_tag: str | None = None
    # Titulares de prensa del tramo — `named_zones` detecta qué zona
    # de un complejo nombró la prensa en el episodio
    titles: frozenset = frozenset()
    # Ítems de prensa del episodio (ORM NewsItem) — la línea
    # temporal municipal los emite como evidencia desplegable
    # ("según prensa"), igual que la fila de Episodios de la ficha
    press_items: list = field(default_factory=list)
    # La prensa del episodio afirma que el cierre declarado nunca se
    # ejecutó ("siguió abierta", "el ayuntamiento no la cerró"): el
    # episodio existe en el registro, no en la arena — la fila lo
    # etiqueta y no cuenta como cierre real
    not_enforced: bool = False
    # PMs de las zonas que la prensa nombró en el episodio (complejo
    # multipunto): vacío si el episodio fue genérico — la fila dice
    # la playa a secas solo si el suceso fue de toda la playa
    zone_beach_ids: list = field(default_factory=list)
    # Fechas del acta cuando la fila muestra el span físico
    # documentado por prensa (physical_closure_span) — la UI las
    # rinde como procedencia: "Sanidad lo registró X–Y"
    official_start: date | None = None
    official_end: date | None = None


def base_name(name: str) -> str:
    """Base de agrupación del episodio: sin sufijo PM y con las
    calas del mismo arenal fusionadas a su raíz curada
    ("PLAYA MEDANO (EL)-CHICA" → "PLAYA MEDANO (EL)"). El alias
    se resuelve por clave normalizada pero devuelve el texto real:
    los LIKE de hermanos dependen del nombre tal cual está en la
    base de datos (con acentos)."""
    core = PM_SUFFIX.sub("", name)
    return ARENAL_BASES.get(normalize_beach_name(core), core)


def _near(a_end: date | None, b_start: date, today: date) -> bool:
    """Un episodio abierto absorbe todo lo posterior; si no, hueco ≤14d
    entre el fin de uno y el inicio del siguiente = mismo episodio."""
    return b_start <= (a_end or today) + EPISODE_GAP


def cluster_episodes(
    eps: list[Episode], today: date | None = None
) -> list[list[Episode]]:
    """Agrupa episodios del mismo punto (base+municipio+beach_id)
    cuyas ventanas se solapan — cada cala de un complejo multipunto
    rinde sus propios cierres (Jardín → El Castillo / Punta Brava /
    El Charcón, Médano → Chica / Leocadio / PM3), no se diluyen en
    una fila del arenal. El hueco ≤14 días solo funde cuando el
    final del grupo es incierto (abierto o estimado): una reapertura
    real (fin firme) hace de frontera — lo que sigue es otra oleada
    aunque esté cerca (Jardín verano-2026: reabrió de verdad el
    14-ago y el cierre del 22-ago es otro episodio, no el mismo).
    Devuelve grupos en el orden de llegada (eps ya deben venir
    ordenados por start asc)."""
    today = today or date.today()
    groups: list[list[Episode]] = []
    for ep in sorted(eps, key=lambda e: e.start):
        for g in groups:
            g0 = g[0]
            if (g0.municipality, g0.base, g0.beach_id) != (
                ep.municipality,
                ep.base,
                ep.beach_id,
            ):
                continue
            g_end = max(e.end or today for e in g)
            if ep.start <= g_end:
                g.append(ep)
                break
            soft_end = any(e.end is None or e.end_estimated for e in g)
            if soft_end and ep.start <= g_end + EPISODE_GAP:
                g.append(ep)
                break
        else:
            groups.append([ep])
    return groups


def merged_episode(g: list[Episode]) -> Episode:
    """Una fila por episodio: playa base, ventana unión, via del mejor
    respaldo (official > measurement > press)."""
    via = (
        "official"
        if any(e.via == "official" for e in g)
        else "measurement"
        if any(e.via == "measurement" for e in g)
        else "press"
    )
    official_obs = next((e.obs for e in g if e.via == "official"), None)
    press_n = sum(e.press_count for e in g)
    if official_obs is not None:
        # Los episodios de prensa ya salen como filas propias
        # ("Cierre según prensa") — repetir la cobertura dentro de la
        # fila oficial era ruido sin desplegable que la justifique
        obs: str | None = official_obs
    else:
        # los eventos sintéticos ya llevan la mención a prensa en su obs
        obs = next((e.obs for e in g if e.obs), None)
    merged_end = (
        None
        if any(e.end is None for e in g)
        else max(e.end for e in g if e.end)
    )
    # Último tramo de cierre: el cierre más reciente del grupo que
    # no supera el fin del episodio — un incidente oficial abierto
    # 110 días con reaperturas de prensa dentro muestra el tramo
    # real del último cierre, no el rato administrativo de Náyade
    leg = max(
        (
            e
            for e in g
            if e.kind == "closure"
            and (merged_end is None or e.start <= merged_end)
        ),
        key=lambda e: e.start,
        default=None,
    )
    last_leg_start = leg.start if leg else None
    # Zonas que la prensa nombró en el episodio: los alias de las
    # calas del complejo (`named_zones`) detectan "la cala Punta
    # Brava" o "Playa Grande y Charcón" en los titulares. Las zonas
    # nombradas se listan en la fila; ninguna → episodio genérico
    # (la fila dice la playa a secas)
    zone_beach_ids: list[int] = []
    if len({e.beach_id for e in g}) > 1:
        named = named_zones(
            [t for e in g for t in e.titles],
            g[0].base,
            g[0].municipality,
        )
        for e in g:
            if e.zone_tag in named and e.beach_id not in zone_beach_ids:
                zone_beach_ids.append(e.beach_id)
    # Un episodio genérico ya fusionado entre hermanos trae los PMs
    # que cubre (prensa sin cala replicada a varias zonas) — se
    # conservan junto a los que la prensa nombró explícitamente
    for e in g:
        for bid in e.zone_beach_ids:
            if bid not in zone_beach_ids:
                zone_beach_ids.append(bid)
    return Episode(
        # El PM representativo es la primera zona nombrada por la
        # prensa o, en su defecto, la del último tramo: al abrir la
        # ficha desde la fila del episodio se ve la zona del suceso,
        # no un PM arbitrario del complejo (Jardín: la etiqueta dice
        # "Punta Brava y El Charcón" pero min() abría El Castillo)
        beach_id=(
            zone_beach_ids[0]
            if zone_beach_ids
            else leg.beach_id
            if leg
            else min(e.beach_id for e in g)
        ),
        base=g[0].base,
        municipality=g[0].municipality,
        kind="closure" if any(e.kind == "closure" for e in g) else "warning",
        start=min(e.start for e in g),
        end=merged_end,
        via=via,
        ref_id=next((e.ref_id for e in g if e.via == "official"), g[0].ref_id),
        obs=obs,
        press_count=press_n,
        # El fin solo es estimado si la fecha que gana vino de la
        # última mención — un cierre oficial posterior lo invalida
        end_estimated=merged_end is not None
        and any(e.end_estimated and e.end == merged_end for e in g),
        # Etiqueta del episodio fusionado: la más específica
        # (_CAUSE_RANK); la mayoría solo desempata al mismo nivel —
        # los eventos de analítica inyectan "Contaminación" genérica
        # y no deben tapar el parámetro que nombró la prensa
        cause=min(
            (
                (c, n)
                for c, n in Counter(e.cause for e in g if e.cause).items()
            ),
            key=lambda cn: (_CAUSE_RANK.get(cn[0], 9), -cn[1]),
            default=(None, 0),
        )[0],
        last_leg_start=last_leg_start,
        zone_beach_ids=zone_beach_ids,
        # La fila es de UN punto: su etiqueta de zona ("PM4", "CHICA")
        # viaja para que la cronología nombre la cala ("Punta Brava")
        pm_label=g[0].pm_label,
        zone_tag=g[0].zone_tag,
        # Evidencia del episodio fusionado: unión de la prensa de los
        # tramos, deduplicada por id (ventanas solapadas recogen el
        # mismo titular dos veces) y ordenada por fecha
        press_items=sorted(
            {n.id: n for e in g for n in e.press_items}.values(),
            key=lambda n: n.published_at or datetime.min,
        ),
        # Basta un tramo con cierre-no-ejecutado para que el episodio
        # fusionado lo herede — el flag se contagia al total
        not_enforced=any(e.not_enforced for e in g),
        # Fechas del acta cuando la fila muestra el span físico — el
        # primer tramo que las lleva aporta la procedencia del papel
        official_start=next(
            (e.official_start for e in g if e.official_start), None
        ),
        official_end=next(
            (e.official_end for e in g if e.official_end), None
        ),
    )


def fuse_official_episodes(rows: list, news_items: list) -> list[list]:
    """Agrupa actas oficiales consecutivas que la prensa demuestra ser
    UNA clausura continua — cada grupo sale como un solo episodio.

    Jardín PM4 (oct-2026): Sanidad registró las actas 28→30-sep y
    5→7-oct, pero la prensa narra una única clausura (anuncio
    "tercera vez" el 30-sep, ni una reapertura hasta el 7-oct — el
    bañista estuvo 8 días cerrado). La nota en la fila cuenta que
    Sanidad lo registró como dos incidencias."""
    groups: list[list] = []
    for inc in sorted(rows, key=lambda i: i.opened_at):
        if groups and _fuse_acta_ok(groups[-1][-1], inc, news_items):
            groups[-1].append(inc)
        else:
            groups.append([inc])
    return groups


def _fuse_acta_ok(a, b, news_items) -> bool:
    """Continuidad entre dos actas exige las TRES condiciones: hueco
    corto, cero reaperturas en él y evidencia positiva (un cierre
    publicado en el hueco que afirma `closed_since` ≤ fin del acta
    anterior — "sigue cerrada desde aquel episodio"). Un hueco
    silencioso NUNCA funde: que nadie cubriera la reapertura no
    prueba continuidad."""
    if a.closed_at is None or b.opened_at is None:
        return False
    # Una nota "Sin calificar" no es un acta de cierre — fundirla
    # distorsionaría su significado administrativo
    if is_ungraded_note(a.observations) or is_ungraded_note(b.observations):
        return False
    if not (0 <= (b.opened_at - a.closed_at).days <= ACTA_FUSE_GAP.days):
        return False
    mid = [
        n
        for n in news_items
        if n.relevant
        and n.published_at
        and a.closed_at < n.published_at.date() <= b.opened_at
    ]
    if any(_voting_type(n) in ("reopening", "resolved") for n in mid):
        return False
    return any(
        _voting_type(n) == "closure"
        and (cs := _closed_since_date(n.closed_since)) is not None
        and cs <= a.closed_at
        for n in mid
    )
