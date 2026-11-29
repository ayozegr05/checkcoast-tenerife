"""Ingesta de contexto de prensa (Hito 8.5): Google News RSS → LLM →
news_items.

Por pasada:
1. fetch_news() → titulares recientes (queries temáticas, dedup por URL)
2. descartar URLs ya vistas (unique), fuentes bloqueadas y sin fecha
3. extract_event() (Gemini) sobre cada titular nuevo, con tope
   `news_max_llm_calls` para acotar el gasto del free tier;
   cuota diaria agotada → salto a `gemini_fallback_model`
3b. segunda pasada híbrida (`_enrich_with_body`): titular sin match o
   sin causa clara → cuerpo del artículo (news_resolve) → re-extraer;
   tope `news_max_body_fetches`
3c. cascada de infraestructura (Hito 11.2): si la vía de playa
   descartó el artículo (no relevante o sin casar) y el titular casa
   el léxico de infra de vertido, se re-extrae con PROMPT_INFRA —
   event_type="infra", tope propio `news_max_infra_calls`, sin push
4. match_beach() conservador → beach_id o None
5. insertar NewsItem: se guardan también los no relevantes y los no
   casados (dedup por url + auditoría); la API solo sirve los casados

Uso: python -m app.ingest_news  (o el shim `python -m scripts.ingest_news`)
"""

import re
import sys
import time
import unicodedata
from collections.abc import Iterable
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

from app.config import settings
from app.db import SessionLocal
from app.models import Beach, BeachState, BeachStatus, NewsItem, Outfall
from app.names import PM_SUFFIX
from app.news_infra import (
    INFRA_EVENT_TYPE,
    INFRA_RE,
    extract_infra_event,
    infra_outfall_for_text,
)
from app.news_llm import (
    EventExtraction,
    GeminiExtractor,
    extract_event,
)
from app.news_matching import (
    _MIN_NAME_LEN,
    _press_key,
    candidate_beaches,
    match_beaches,
)
from app.news_resolve import resolve_and_fetch
from app.news_sources import (
    GUIA_SOURCE,
    RawArticle,
    backfill_geo_terms,
    fetch_backfill,
    fetch_guia_page,
    fetch_guia_sitemap,
    fetch_news,
    outlet_keys,
    outlets_match,
    source_excluded,
)
from app.news_zones import narrow_hits_by_zone
from app.queries import _short_cause, _voting_type, is_sea_state_cause

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _norm_key(s: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


# Solo estos eventos de prensa despiertan el móvil; el resto queda como
# contexto en la ficha
_PRESS_PUSH_EVENTS = {"closure", "warning", "reopening"}

# Titular de proceso administrativo/judicial (sanción, multa,
# expediente, condena, fiscalía…): la noticia versa sobre la gestión
# de un suceso pasado — no es testimonio del estado actual del agua.
# "denuncia" NO entra: en boca de vecinos/activistas es reporte de un
# problema vigente, no un trámite ("vecinos denuncian vertidos")
_PROCEDURAL_RE = re.compile(
    r"multa|sancion|expediente|condena|sentencia|juicio|"
    r"fiscal[ií]a|indemniz|pagar[áa]\b|pague\b",
    re.IGNORECASE,
)
# Afirmación de suceso vigente en el propio titular: si dice que la
# playa cierra, está cerrada, prohibida o al baño vetado, el suceso es
# actual aunque también hable de la sanción (Benijo: "multas a quienes
# ACCEDAN a la playa cerrada" — corrobora el cierre, no lo inventa)
_STATE_ASSERT_RE = re.compile(
    r"cierr|cerrad|prohib|reabr|abiert|acced|ba[ñn]",
    re.IGNORECASE,
)


def _procedural_title(title: str) -> bool:
    """Titular sobre proceso administrativo/judicial sin afirmación
    de estado vigente — una multa por un vertido pasado no debe votar
    cierre/aviso en la playa (Punta Brava oct-2026: 'El Cabildo
    sanciona a Aqualia' salió 'pollution' y fabricó un aviso falso)."""
    return bool(
        _PROCEDURAL_RE.search(title) and not _STATE_ASSERT_RE.search(title)
    )


# Ventana de dedup: noticias del mismo evento suelen salir en días
# consecutivos — un push por evento, no por titular
_PRESS_PUSH_DAYS = 7
# Una reapertura solo notifica si cerraba un episodio: alerta de
# prensa reciente (misma ventana que /alerts) o estado oficial no-open
_REOPEN_CLOSURE_DAYS = 21


def _press_push_candidate(
    db, beach: Beach, event_type: str | None, published_at, exclude_id=None
) -> bool:
    """¿Esta noticia abre una alerta de prensa nueva digna de push?

    No si es un eco del mismo evento (otro medio contando lo mismo),
    si la noticia es vieja (recasada de pasadas) o si el estado oficial
    ya la cubre — en ese caso el push oficial ya salió."""
    if event_type not in _PRESS_PUSH_EVENTS or not published_at:
        return False
    now = datetime.now(UTC)
    if now - published_at > timedelta(days=_PRESS_PUSH_DAYS):
        return False
    echo_q = db.query(NewsItem.id).filter(
        NewsItem.beach_id == beach.id,
        NewsItem.event_type == event_type,
        NewsItem.published_at >= now - timedelta(days=_PRESS_PUSH_DAYS),
    )
    if exclude_id is not None:
        echo_q = echo_q.filter(NewsItem.id != exclude_id)
    echo = echo_q.first()
    if echo:
        return False
    latest = (
        db.query(BeachStatus)
        .filter(BeachStatus.beach_id == beach.id)
        .order_by(BeachStatus.reported_at.desc())
        .first()
    )
    if event_type == "reopening":
        # Una reapertura sin cierre previo (ni prensa ni oficial) no
        # cambia nada visible — sería ruido
        had_press_closure = (
            db.query(NewsItem.id)
            .filter(
                NewsItem.beach_id == beach.id,
                NewsItem.event_type == "closure",
                NewsItem.published_at
                >= now - timedelta(days=_REOPEN_CLOSURE_DAYS),
            )
            .first()
            is not None
        )
        officially_closed = latest is not None and latest.status in (
            BeachState.closed,
            BeachState.warning,
        )
        return had_press_closure or officially_closed
    if (
        latest
        and event_type == "warning"
        and latest.status in (BeachState.closed, BeachState.warning)
    ):
        return False
    # Un cierre de prensa con la playa ya cerrada oficialmente no
    # cambia el estado pero SÍ es un hecho nuevo (4º cierre de Jardín,
    # "cierre definitivo" de Los Roques) — sale por el canal noticias
    return True


def _long_standing_closure(item: NewsItem) -> bool:
    """`closed_since` ISO parcial fechado >30 días atrás: la noticia
    narra un cierre crónico (playa clausurada hace meses/años), no un
    cierre nuevo."""
    cs = item.closed_since
    if not cs:
        return False
    try:
        parts = [int(p) for p in cs.split("-")]
        start = date(
            parts[0],
            parts[1] if len(parts) > 1 else 1,
            parts[2] if len(parts) > 2 else 1,
        )
    except ValueError:
        return False
    return start <= date.today() - timedelta(days=30)


def _press_saga_context(db, beach: Beach, items: list[NewsItem]) -> bool:
    """¿Este 'closure' de prensa es contexto de una saga, no un cambio
    de estado físico? → canal noticias en vez de alerta de cierre.

    Tres señales: el texto dice que el cierre declarado nunca se
    ejecutó o es una clausura definitiva de playa ya cerrada
    (`closure_not_enforced`), afirma un cierre crónico vigente
    (`closed_since` >30 d), o la playa ya consta cerrada oficialmente.
    """
    if any(
        bool(it.closure_not_enforced) or _long_standing_closure(it)
        for it in items
    ):
        return True
    latest = (
        db.query(BeachStatus)
        .filter(BeachStatus.beach_id == beach.id)
        .order_by(BeachStatus.reported_at.desc())
        .first()
    )
    return latest is not None and latest.status == BeachState.closed


# Causas ya específicas (parámetro medido, sustancia o fenómeno físico
# nombrado): con ellas el cuerpo no añadiría nada al porqué. OJO:
# "fecal" NO es terminal — es la familia; el parámetro real (E. coli /
# enterococos) suele vivir solo en el cuerpo, así que "contaminación
# fecal" a secas SÍ dispara la descarga.
_SPECIFIC_CAUSE_KEYS = (
    "enterococo",
    "coli",
    "gasoil",
    "hidrocarburo",
    "fuel",
    "alga",
    "medusa",
    "desprend",
    "talud",
    "derrumbe",
    "corrimiento",
    "colapso",
    "socav",
)


def _cause_is_generic(cause: str | None) -> bool:
    """La causa dice el "qué" sin el "por qué" específico ("mala calidad
    del agua", "contaminación", "vertido" a secas, "avance del mar") —
    el cuerpo del artículo suele nombrar el parámetro o la sustancia
    real, así que merece la descarga."""
    if not cause:
        return False
    t = "".join(
        c
        for c in unicodedata.normalize("NFD", cause.lower())
        if unicodedata.category(c) != "Mn"
    )
    return not any(k in t for k in _SPECIFIC_CAUSE_KEYS)


def _name_is_ambiguous(
    ext: EventExtraction, hits: list[Beach], beaches: list[Beach]
) -> bool:
    """El nombre extraído también es parte del nombre de otra playa
    distinta a las casadas — el titular pudo nombrar la localidad y
    no la playa ("una playa de El Médano" siendo en realidad Leocadio
    Machado). Merece el cuerpo para desambiguar."""
    target = _press_key(ext.beach_name or "")
    if len(target) < _MIN_NAME_LEN:
        return False
    hit_ids = {b.id for b in hits}
    for b in beaches:
        if b.id in hit_ids:
            continue
        keys = [_press_key(b.name)] + [
            _press_key(a) for a in (getattr(b, "press_aliases", None) or [])
        ]
        if any(target in k and k != target for k in keys):
            return True
    return False


# Vocabulario de cierres por gestión de visitantes (aforo COVID,
# parking lleno, acceso de vehículos): no son episodios del agua ni
# de riesgo físico — el bañista puede seguir bañándose, lo que se
# corta es la capacidad o el acceso rodado
_NON_SANITARY_KEYS = (
    "aforo",
    "ocupacion",
    "masific",
    "aparcamiento",
    "parking",
    "vehiculo",
    "afluencia de vehiculos",
)


def _non_sanitary_access(ext: EventExtraction, title: str) -> bool:
    """Cierre/aviso por aforo o acceso de vehículos — el LLM a veces
    los marca relevant cuando el titular dice literalmente "cierran
    la playa" (Gaviotas jul-2021: cierre por alta ocupación)."""
    if ext.event_type not in ("closure", "warning"):
        return False
    t = "".join(
        c
        for c in unicodedata.normalize(
            "NFD", f"{title} {ext.cause or ''}".lower()
        )
        if unicodedata.category(c) != "Mn"
    )
    return any(k in t for k in _NON_SANITARY_KEYS)


def _enrich_with_body(
    art: RawArticle,
    ext: EventExtraction,
    hits: list[Beach],
    beaches: list[Beach],
    extractor,
    rescue: bool = False,
) -> tuple[EventExtraction | None, list[Beach], bool, bool, str | None]:
    """Devuelve (ext, hits, consumió_descarga, verificado_por_cuerpo,
    cuerpo). `verificado_por_cuerpo` es True cuando la extracción
    devuelta se obtuvo del cuerpo completo — distinto de la mera
    descarga, que también ocurre cuando el fetch del cuerpo falla.
    `cuerpo` permite a la vía de infra reutilizar el texto ya bajado
    sin un segundo fetch (piggyback)."""
    """Segunda pasada híbrida: titular → cuerpo del artículo.

    Se dispara cuando el titular no basta: noticia relevante que no casó
    con ninguna playa (el cuerpo puede nombrar el municipio), cuya causa
    no está clara (ausente o puramente mecanismo, p.ej. "acceso
    prohibido"), es genérica ("mala calidad del agua"/"contaminación"/
    "vertido" a secas — el cuerpo suele nombrar enterococos, E. coli o
    la sustancia) o es "Obras" — la categoría más tramposa: un
    titular que habla de "materiales de obra"/"obras de emergencia" suele
    describir el mecanismo y el cuerpo revela el vertido o el
    desprendimiento real (Candelaria: "obstrucción por materiales de
    obra" era un vertido).

    Las reaperturas SIEMPRE pasan por cuerpo: es el evento más caro de
    equivocar (marcaría abierta una playa cerrada) y un titular ambiguo
    tipo "agilizan las obras para reabrir" se desmonta leyendo el texto
    — un medio con cuerpo verificado vale como corroboración de episodio.

    `rescue=True` (re-extracción): un ítem guardado como relevante cuya
    nueva lectura del titular dice no-relevante se contrasta con el
    cuerpo antes de degradar — el titular pudo extraerse mal, o la fila
    original se extrajo con cuerpo. ext=None en la salida significa
    "sin evidencia nueva: conservar la fila como estaba"."""
    if not ext.relevant:
        if not rescue:
            return ext, hits, False, False, None
        body = resolve_and_fetch(art.url)
        if not body:
            return None, hits, True, False, None
        ext2 = extract_event(
            replace(art, body=body),
            extractor,
            candidates=candidate_beaches(beaches, art.title, body),
        )
        time.sleep(2)
        if ext2 is not None and ext2.relevant:
            return (
                ext2,
                match_beaches(ext2, beaches, title=art.title),
                True,
                True,
                body,
            )
        if ext2 is None:
            return None, hits, True, False, body
        return ext, hits, True, False, body  # el cuerpo confirma: no relevante
    cause = _short_cause(ext.cause)
    if (
        hits
        and ext.event_type not in ("closure", "reopening")
        and cause is not None
        and cause != "Obras"
        and not _cause_is_generic(ext.cause)
        and not _name_is_ambiguous(ext, hits, beaches)
    ):
        return ext, hits, False, False, None
    body = resolve_and_fetch(art.url)
    if not body:
        return ext, hits, True, False, None
    ext2 = extract_event(
        replace(art, body=body),
        extractor,
        candidates=candidate_beaches(beaches, art.title, body),
    )
    time.sleep(2)  # segunda llamada LLM: respirar igual que la primera
    if ext2 is None:
        # Fallo del proveedor: no convertirlo en una extracción confirmada.
        return None, hits, True, False, body
    if not ext2.relevant:
        # El cuerpo no confirma el evento del titular. Conservar contexto
        # evita tanto inventar un cierre como perder la noticia por paywall.
        return (
            replace(
                ext,
                event_type="other",
                scope=None,
                closed_since=None,
                closure_not_enforced=None,
            ),
            hits,
            True,
            False,
            body,
        )
    return (
        ext2,
        match_beaches(ext2, beaches, title=art.title),
        True,
        True,
        body,
    )


def _push_key(beach: Beach, event_type: str) -> tuple[str, str, str]:
    """Playas multi-PM comparten alerta: una sola notificación por playa
    base + municipio + tipo de evento."""
    base = PM_SUFFIX.sub("", beach.name)
    return (base, beach.municipality or "", event_type)


def _rematch_pending(db, beaches: list[Beach], to_notify: dict) -> int:
    """Reintenta casar relevantes sin playa de pasadas anteriores.

    Recupera noticias cuando mejora el matcher o entran playas nuevas —
    sin gasto LLM (usa lo ya extraído)."""
    pending = (
        db.query(NewsItem)
        .filter(
            NewsItem.relevant.is_(True),
            NewsItem.beach_id.is_(None),
            # Los NULL con locked=True son curaduría manual (p.ej. un
            # titular sin playa nombrada no se casa por proximidad)
            NewsItem.locked.is_(False),
            NewsItem.url.notin_(
                db.query(NewsItem.url).filter(NewsItem.locked.is_(True))
            ),
        )
        .all()
    )
    rematched = 0
    for item in pending:
        ext = EventExtraction(
            relevant=True,
            confidence=item.confidence or 0.0,
            beach_name=item.extracted_beach,
            municipality=item.extracted_municipality,
        )
        hits = match_beaches(ext, beaches, title=item.title)
        hits = narrow_hits_by_zone(
            hits, item.extracted_beach, item.title, all_beaches=beaches
        )
        if not hits:
            continue
        # La URL puede tener ya réplicas casadas a algunos de los hits
        # — solo se asignan playas sin fila, o revienta el unique
        # (url, beach_id)
        existing = {
            r
            for (r,) in db.query(NewsItem.beach_id).filter(
                NewsItem.url == item.url,
                NewsItem.beach_id.isnot(None),
            )
        }
        free_hits = list(
            {b.id: b for b in hits if b.id not in existing}.values()
        )
        if not free_hits:
            continue
        item.beach_id = free_hits[0].id
        for b in free_hits[1:]:  # misma playa, otro PM: replica la noticia
            db.add(
                NewsItem(
                    url=item.url,
                    title=item.title,
                    source=item.source,
                    published_at=item.published_at,
                    relevant=True,
                    beach_id=b.id,
                    event_type=item.event_type,
                    cause=item.cause,
                    scope=item.scope,
                    evidence_quote=item.evidence_quote,
                    closed_since=item.closed_since,
                    closure_not_enforced=item.closure_not_enforced,
                    extracted_beach=item.extracted_beach,
                    extracted_municipality=item.extracted_municipality,
                    confidence=item.confidence,
                    body_verified=item.body_verified,
                    infra_outfall_id=item.infra_outfall_id,
                    infra_checked_at=item.infra_checked_at,
                    infra_cause=item.infra_cause,
                )
            )
        rematched += 1
        for b in hits:
            # Las guías evergreen no despiertan push: una ficha
            # actualizada no es una noticia de última hora
            if item.source == GUIA_SOURCE:
                continue
            # Estado del mar (oleaje/temporal) no despierta push:
            # la app avisa de agua/vertidos, no es un parte meteo
            vt = _voting_type(item) or ""
            if not is_sea_state_cause(item.cause) and _press_push_candidate(
                db,
                b,
                vt,
                item.published_at,
                exclude_id=item.id,
            ):
                item.push_pending = True
                key = _push_key(b, vt)
                to_notify.setdefault(key, (b, vt, []))
                to_notify[key][2].append(item)
    if rematched:
        db.commit()
    return rematched


def _sync_guia(db, beaches: list[Beach], extractor) -> int:
    """Guías evergreen de Guía Islas Canarias (Benijo y el resto).

    No son noticias sino fichas mantenidas que afirman el estado real
    ("acceso cerrado desde julio de 2024") — no despiertan push. El
    sitemap trae `lastmod` por URL: solo se re-descarga/extrae una
    guía cuando su ficha cambió desde la última vez que la guardamos.
    """
    try:
        pages = fetch_guia_sitemap()
    except Exception:
        return 0
    synced = 0
    for url, lastmod in pages:
        if lastmod is None:
            continue
        if synced >= settings.news_max_guia_fetches:
            break  # free tier: el resto de fichas, en la próxima pasada
        rows = (
            db.query(NewsItem)
            .filter(NewsItem.url == url, NewsItem.source == GUIA_SOURCE)
            .all()
        )
        if any(r.locked for r in rows):
            continue
        if rows and all(
            r.published_at is not None and r.published_at >= lastmod
            for r in rows
        ):
            continue  # la ficha no cambió desde la última pasada
        fetched = fetch_guia_page(url)
        if fetched is None:
            continue
        title, body = fetched
        art = RawArticle(
            title=title,
            url=url,
            source=GUIA_SOURCE,
            published_at=lastmod,
            body=body,
        )
        ext = extract_event(
            art,
            extractor,
            candidates=candidate_beaches(beaches, title, body),
        )
        if ext is None:
            continue  # fallo del proveedor: reintento la próxima pasada
        hits = match_beaches(ext, beaches, title=title) if ext.relevant else []
        hits = narrow_hits_by_zone(
            hits, ext.beach_name, title, body=body, all_beaches=beaches
        )
        if rows:
            # Ficha ya vista: actualizamos la extracción en las filas
            # que existan (la misma URL replicada por PM)
            for row in rows:
                row.relevant = ext.relevant
                row.event_type = ext.event_type
                row.cause = ext.cause
                row.scope = ext.scope
                row.evidence_quote = ext.evidence_quote
                row.closed_since = ext.closed_since
                row.extracted_beach = ext.beach_name
                row.extracted_municipality = ext.municipality
                row.confidence = ext.confidence
                row.title = title
                row.published_at = lastmod
            # Si antes no casó y ahora sí (o casan más PMs), se rellena
            # primero la fila sin playa (si existe) y se crean las que
            # falten — así _rematch_pending no duplica en la próxima
            # pasada
            have = {r.beach_id for r in rows}
            for b in hits:
                if b.id in have:
                    continue
                free = next((r for r in rows if r.beach_id is None), None)
                if free is not None:
                    free.beach_id = b.id
                else:
                    db.add(
                        NewsItem(
                            url=url,
                            title=title,
                            source=GUIA_SOURCE,
                            published_at=lastmod,
                            relevant=ext.relevant,
                            beach_id=b.id,
                            event_type=ext.event_type,
                            cause=ext.cause,
                            scope=ext.scope,
                            evidence_quote=ext.evidence_quote,
                            closed_since=ext.closed_since,
                            closure_not_enforced=ext.closure_not_enforced,
                            extracted_beach=ext.beach_name,
                            extracted_municipality=ext.municipality,
                            confidence=ext.confidence,
                        )
                    )
                have.add(b.id)
            db.commit()
        else:
            guia_beaches: Iterable[Beach | None] = hits or [None]
            for beach in guia_beaches:
                db.add(
                    NewsItem(
                        url=url,
                        title=title,
                        source=GUIA_SOURCE,
                        published_at=lastmod,
                        relevant=ext.relevant,
                        beach_id=beach.id if beach else None,
                        event_type=ext.event_type,
                        cause=ext.cause,
                        scope=ext.scope,
                        closed_since=ext.closed_since,
                        closure_not_enforced=ext.closure_not_enforced,
                        extracted_beach=ext.beach_name,
                        extracted_municipality=ext.municipality,
                        confidence=ext.confidence,
                    )
                )
            db.commit()
        synced += 1
        time.sleep(2)
    return synced


def _backfill_keys(beaches: list[Beach]) -> list[str]:
    """Claves de prensa base (sin sufijo PM) de cada playa nombrada —
    una query por playa en el backfill."""
    return sorted(
        {
            k
            for b in beaches
            for k in (
                [_press_key(PM_SUFFIX.sub("", b.name))]
                + [
                    _press_key(a)
                    for a in (getattr(b, "press_aliases", None) or [])
                ]
            )
            if b.name and len(k) >= _MIN_NAME_LEN
        }
    )


def run(
    backfill_year: int | None = None,
) -> tuple[int, int, int, int]:
    """(relevantes insertadas, titulares procesados, recasadas, errores
    LLM del proveedor — pasada principal).

    backfill_year: ingesta histórica de un año concreto vía operadores
    de fecha de Google News. Sin topes de llamadas (el volumen lo acota
    el prefiltro local), sin sweep de guías, sin rematch y SIN push:
    noticias de hace un año no despiertan el móvil."""
    if not settings.gemini_api_key:
        print("[news] GEMINI_API_KEY no configurada, se omite la ingesta")
        return 0, 0, 0, 0

    backfill = backfill_year is not None
    extractor = GeminiExtractor(
        api_key=settings.gemini_api_key,
        model=settings.gemini_model,
        fallback_model=settings.gemini_fallback_model,
    )

    db = SessionLocal()
    inserted = processed = llm_errors = 0
    to_notify: dict[
        tuple[str, str, str], tuple[Beach, str, list[NewsItem]]
    ] = {}
    try:
        beaches = db.query(Beach).all()
        outfalls = db.query(Outfall).all()  # atribución infra por topónimo
        if backfill_year is not None:
            articles = fetch_backfill(
                backfill_year,
                _backfill_keys(beaches),
                backfill_geo_terms(beaches),
            )
        else:
            articles = fetch_news()

        seen = {url for (url,) in db.query(NewsItem.url).all()}
        # Mismo artículo por dos vías (redirect Google News + URL directa
        # del feed del medio): dedup extra por (título, medio, día) en
        # TODAS las fuentes — el artículo ya guardado por el feed debe
        # bloquear también su réplica vía Google. El medio se compara
        # por clave canónica (outlet_keys): Google guarda
        # "Radio Televisión Canaria" / "diariodeavisos.elespanol.com"
        # y el feed "RTVC" / "Diario de Avisos".
        seen_triples = [
            (_norm_key(t), outlet_keys(s), p.date() if p else None)
            for t, s, p in db.query(
                NewsItem.title, NewsItem.source, NewsItem.published_at
            )
        ]
        fresh = []
        for a in articles:
            if not a.url or a.url in seen or source_excluded(a.source):
                continue
            tk, sk = _norm_key(a.title), outlet_keys(a.source)
            day = a.published_at.date() if a.published_at else None
            if any(
                et == tk and ed == day and outlets_match(sk, ek)
                for et, ek, ed in seen_triples
            ):
                continue
            # también dentro del lote: el mismo artículo puede llegar
            # por dos URLs en la misma pasada
            seen_triples.append((tk, sk, day))
            fresh.append(a)
        fresh.sort(key=lambda a: a.published_at or _EPOCH, reverse=True)
        # Backfill sin tope de extracciones ni de cuerpos: el prefiltro
        # local ya recortó el grueso del ruido y un límite cortaría
        # episodios al azar según el orden de la lista
        llm_left = len(fresh) if backfill else settings.news_max_llm_calls
        body_left = len(fresh) if backfill else settings.news_max_body_fetches
        # Vía de infra de vertido con cuota propia: no compite con el
        # presupuesto de titulares de playa
        infra_left = len(fresh) if backfill else settings.news_max_infra_calls

        for art in fresh[:llm_left]:
            processed += 1
            ext = extract_event(
                art,
                extractor,
                candidates=candidate_beaches(beaches, art.title),
            )
            if ext is None:
                llm_errors += 1  # fallo del proveedor (cuota, 5xx, parse)
                continue  # se reintenta la próxima pasada
            # Cierre por aforo/acceso vehicular: no es un episodio del
            # agua ni del baño aunque el titular diga "cierran la playa"
            if ext.relevant and _non_sanitary_access(ext, art.title):
                ext = replace(ext, relevant=False)
            hits = (
                match_beaches(ext, beaches, title=art.title)
                if ext.relevant
                else []
            )
            verified = False
            body = None
            if body_left > 0:
                ext, hits, used, verified, body = _enrich_with_body(
                    art, ext, hits, beaches, extractor
                )
                body_left -= used
                if ext is None:
                    # cuerpo sin evidencia nueva o re-extracción fallida:
                    # no se inserta fila y se reintenta la próxima pasada
                    continue
            # Complejo multi-cala: si el titular o el nombre extraído
            # ya nombran la zona ("Playa Grande", "Charcón") se asigna
            # solo a su PM; si no, el cuerpo del artículo suele citar
            # el bando con las calas — un fetch sin LLM basta. Sin
            # mención de zona quedan todos los PMs (conservador)
            hits = narrow_hits_by_zone(
                hits, ext.beach_name, art.title, all_beaches=beaches
            )
            if (
                len(hits) > 1
                and ext.event_type in _PRESS_PUSH_EVENTS
                and body_left > 0
                and body is None
            ):
                body = resolve_and_fetch(art.url)
                body_left -= 1
            if len(hits) > 1 and ext.event_type in _PRESS_PUSH_EVENTS and body:
                hits = narrow_hits_by_zone(
                    hits,
                    ext.beach_name,
                    art.title,
                    body=body,
                    all_beaches=beaches,
                )
            # Cascada de infraestructura (Hito 11.2): la vía de playa
            # no resolvió el artículo y el titular habla de la
            # instalación de vertido → se re-extrae con PROMPT_INFRA
            if (
                infra_left > 0
                and (not ext.relevant or not hits)
                and INFRA_RE.search(art.title)
            ):
                infra_left -= 1
                ext2 = extract_infra_event(art, extractor)
                time.sleep(2)  # segunda llamada LLM: respirar igual
                if ext2 is not None and ext2.relevant:
                    # La extracción de infra vino del titular aunque el
                    # cuerpo ya estuviera bajado: no es body_verified
                    ext, verified = ext2, False
                    hits = narrow_hits_by_zone(
                        match_beaches(ext2, beaches, title=art.title),
                        ext2.beach_name,
                        art.title,
                        all_beaches=beaches,
                    )
            # Enriquecimiento infra de lo ya resuelto como noticia de
            # playa (Hito 11, A+B): el artículo puede servir a las dos
            # fichas — la playa conserva su extracción; el emisario
            # gana la atribución del punto y el hecho de infraestructura
            # del cuerpo ("la fisura está en el emisario de Punta
            # Brava"). Nunca despierta push ni toca `cause`.
            infra_outfall_id = None
            infra_checked_at = None
            infra_cause = None
            if ext.relevant and INFRA_RE.search(art.title):
                if body is None and body_left > 0:
                    body = resolve_and_fetch(art.url)
                    body_left -= 1
                infra_outfall_id = infra_outfall_for_text(
                    f"{art.title} {body or ''}", outfalls
                )
                if body:
                    infra_checked_at = datetime.now(UTC)
                if (
                    body
                    and ext.event_type != INFRA_EVENT_TYPE
                    and infra_left > 0
                    and INFRA_RE.search(body)
                ):
                    # Pasada LLM sobre el cuerpo (B): causa de infra
                    # fina ("obstrucción por toallitas") sin pisar la
                    # de playa — cuota infra propia, no la de playas
                    infra_left -= 1
                    ext_i = extract_infra_event(
                        replace(art, body=body), extractor
                    )
                    time.sleep(2)
                    if ext_i is not None and ext_i.relevant:
                        infra_cause = ext_i.cause
            # Guardarraíl de titulares de proceso: una sanción por un
            # suceso pasado no afirma el estado actual de la playa —
            # degrada el voto (closure/warning/pollution); si el texto
            # nombra la instalación pasa a 'infra' y se casa con el
            # emisario (la noticia sirve en su ficha), si no, a 'other'
            if (
                ext.relevant
                and ext.event_type in ("closure", "warning", "pollution")
                and _procedural_title(art.title)
            ):
                ext = replace(
                    ext,
                    event_type=(
                        INFRA_EVENT_TYPE
                        if INFRA_RE.search(art.title)
                        else "other"
                    ),
                )
            # una fila por PM de la playa
            press_beaches: Iterable[Beach | None] = hits or [None]
            for beach in press_beaches:
                item = NewsItem(
                    url=art.url,
                    title=art.title,
                    source=art.source,
                    published_at=art.published_at,
                    relevant=ext.relevant,
                    beach_id=beach.id if beach else None,
                    event_type=ext.event_type,
                    cause=ext.cause,
                    scope=ext.scope,
                    evidence_quote=ext.evidence_quote,
                    closed_since=ext.closed_since,
                    closure_not_enforced=ext.closure_not_enforced,
                    extracted_beach=ext.beach_name,
                    extracted_municipality=ext.municipality,
                    confidence=ext.confidence,
                    body_verified=verified,
                    infra_outfall_id=infra_outfall_id,
                    infra_checked_at=infra_checked_at,
                    infra_cause=infra_cause,
                )
                if (
                    not backfill
                    and beach
                    and ext.event_type is not None
                    # Oleaje/temporal de mar no despierta push — la
                    # app avisa de agua y vertidos, no de meteo
                    and not is_sea_state_cause(ext.cause)
                    and _press_push_candidate(
                        db, beach, _voting_type(item), art.published_at
                    )
                ):
                    item.push_pending = True
                    vt = _voting_type(item) or ""
                    key = _push_key(beach, vt)
                    to_notify.setdefault(key, (beach, vt, []))
                    to_notify[key][2].append(item)
                db.add(item)
            try:
                db.commit()  # por artículo: no perder dedup si revienta
            except Exception:
                db.rollback()  # una fila mala no aborta la pasada
                continue
            inserted += ext.relevant
            time.sleep(2)  # free tier de Gemini: respirar entre llamadas
        rematched = 0
        if not backfill:
            rematched = _rematch_pending(db, beaches, to_notify)
            guia = _sync_guia(db, beaches, extractor)
            if guia:
                print(
                    f"[guia] {guia} fichas de Guía Islas Canarias "
                    f"sincronizadas"
                )
            # Push de alertas de prensa: tras confirmar los inserts
            from app.notify import notify_press_event

            # Reintento: lo que una pasada anterior quiso notificar y
            # no salió (red caída, Expo 5xx, proceso muerto) se vuelve
            # a encolar mientras siga dentro de la ventana de dedup
            queued = {it.id for v in to_notify.values() for it in v[2]}
            stale = (
                db.query(NewsItem)
                .filter(
                    NewsItem.push_pending.is_(True),
                    NewsItem.pushed_at.is_(None),
                    NewsItem.published_at
                    >= datetime.now(UTC) - timedelta(days=_PRESS_PUSH_DAYS),
                )
                .all()
            )
            for it in stale:
                if it.id in queued:
                    continue
                b = it.beach
                # Mar agitado/temporal tampoco por el camino de
                # reintento: marcado para no volver a encolarse
                if (
                    b is None
                    or _voting_type(it) not in _PRESS_PUSH_EVENTS
                    or is_sea_state_cause(it.cause)
                ):
                    it.pushed_at = datetime.now(UTC)  # nunca saldrá
                    continue
                vt = _voting_type(it) or ""
                key = _push_key(b, vt)
                to_notify.setdefault(key, (b, vt, []))
                to_notify[key][2].append(it)

            now = datetime.now(UTC)
            for beach, ev, items in to_notify.values():
                try:
                    sent = notify_press_event(
                        db,
                        beach,
                        ev,
                        already_closed=ev == "closure"
                        and _press_saga_context(db, beach, items),
                    )
                except Exception as e:
                    print(f"[push] fallo en {beach.name} ({ev}): {e}")
                    sent = 0
                if sent:
                    for it in items:
                        it.pushed_at = now
                        it.push_pending = False
                    db.commit()
        # Incluye errores en la segunda pasada y en la vía de infra.
        return (
            inserted,
            processed,
            rematched,
            max(llm_errors, extractor.failures),
        )
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def main() -> None:
    # Uso: python -m app.ingest_news [--backfill AÑO]
    # (o el shim python -m scripts.ingest_news)
    year = None
    argv = sys.argv[1:]
    if "--backfill" in argv:
        year = int(argv[argv.index("--backfill") + 1])
    inserted, processed, rematched, llm_errors = run(backfill_year=year)
    print(
        f"News: {inserted} relevantes insertadas ({processed} procesados, "
        f"{rematched} recasadas, {llm_errors} errores LLM)"
    )


if __name__ == "__main__":
    main()
