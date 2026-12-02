"""Cliente de MusicBrainz: prioriza la base PostgreSQL local si está activa y usa la API pública (ws/2) como respaldo."""

import logging
import threading
import time
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from uuid import UUID

import httpx
import psycopg

from . import musicbrainz_db as mb_db
from .config import get_settings, read_env, validate_postgres_dsn
from .content import explicit_metadata
from .music_search import can_fuzz, fuzzy_query, rank_candidates

logger = logging.getLogger(__name__)


def _env(name: str) -> str:
    """Variable de entorno o, si no está, la de .env.local en la raíz del repo."""
    return read_env(name)


API = "https://musicbrainz.org/ws/2"
# MusicBrainz pide un User-Agent que identifique la aplicación.
USER_AGENT = _env("MUSICBRAINZ_USER_AGENT") or "GraphU/0.1 (proyecto academico)"
LASTFM_API_KEY = _env("LASTFM_API_KEY")

_ALLOWED_RELEASE_STATUS = "official"
_ALLOWED_RELEASE_TYPES = frozenset({"single", "ep", "album"})
# Los tipos secundarios (recopilatorio, directo, banda sonora, remix, demo, DJ-mix…) se descartan
# después en _release_matches: en Lucene, NOT secondarytype quitaría también la grabación de estudio
# si además aparece en algún recopilatorio.
_SEARCH_RELEASE_FILTER = "status:official AND (primarytype:single OR primarytype:ep OR primarytype:album)"

_client = httpx.Client(base_url=API, headers={"User-Agent": USER_AGENT}, timeout=8)
_lock = threading.Lock()
_last_request = 0.0

_DB_CHECK_TTL = 15.0
_db_lock = threading.RLock()
_db_status_cache: tuple[str, bool, float] | None = None
_last_logged_source: str | None = None
_active_local_identity: str | None = None
_source_epoch = 0
_source_epoch_lock = _db_lock
_pinned_catalog: ContextVar[tuple[str, str | None] | None] = ContextVar("graphu_pinned_catalog", default=None)


class MusicBrainzError(Exception):
    def __init__(self, message: str, status: int = 503, code: str | None = None):
        super().__init__(message)
        self.status = status
        if code is not None:
            self.code = code
        elif status == 404:
            self.code = "NOT_FOUND"
        elif status == 400:
            self.code = "INVALID_REQUEST"
        else:
            self.code = "CATALOG_UNAVAILABLE"


class PinnedCatalogError(MusicBrainzError):
    """The source fixed for this request failed and must not be replaced."""


@contextmanager
def pin_catalog():
    """Choose one source and DSN for this request; never fail over mid-request."""
    dsn = _resolved_dsn()
    if dsn and mb_db.is_active(dsn):
        selected = ("local_db", dsn)
    elif get_settings().allow_public_api_fallback:
        selected = ("public_api", None)
    else:
        raise MusicBrainzError("El catálogo musical no está disponible temporalmente.", 503,
                               "CATALOG_UNAVAILABLE")
    token = _pinned_catalog.set(selected)
    try:
        yield
    finally:
        _pinned_catalog.reset(token)


def catalog_is_pinned() -> bool:
    return _pinned_catalog.get() is not None


def pinned_local_dsn() -> str:
    """Return the fixed local source for a read-only operation that has no API equivalent."""
    pinned = _pinned_catalog.get()
    if pinned is None or pinned[0] != "local_db" or not pinned[1]:
        raise MusicBrainzError("Esta estrategia requiere el catálogo local de MusicBrainz.", 503,
                               "GRAPH_LOCAL_CATALOG_REQUIRED")
    return pinned[1]


def _log_source(source: str) -> None:
    global _last_logged_source, _source_epoch
    with _source_epoch_lock:
        if source != _last_logged_source:
            _last_logged_source = source
            _source_epoch += 1
            if source == "local_db":
                logger.info("MusicBrainz: base de datos local activa; usando PostgreSQL local.")
            else:
                logger.info("MusicBrainz: base local inactiva o no configurada; usando API pública.")


def catalog_source_revision() -> int:
    """Monotonic process-local token recording every observed source transition."""
    if catalog_is_pinned():
        return 0  # The request cannot switch source or DSN, regardless of other threads.
    with _source_epoch_lock:
        return _source_epoch


def _publish_source(source: str, local_identity: str | None = None) -> None:
    """Publish effective source and local identity together; never log the DSN."""
    global _active_local_identity, _source_epoch
    with _db_lock:
        if source == "local_db" and _last_logged_source == source and _active_local_identity != local_identity:
            _source_epoch += 1
        _active_local_identity = local_identity if source == "local_db" else None
        _log_source(source)


def _resolved_dsn() -> str:
    return validate_postgres_dsn(_env("MUSICBRAINZ_DATABASE_URL"))


def is_local_db_active(force: bool = False) -> bool:
    """Comprueba si la base local de MusicBrainz está configurada y activa."""
    global _db_status_cache
    dsn = _resolved_dsn()
    if not dsn:
        _publish_source("public_api")
        return False

    now = time.monotonic()
    with _db_lock:
        if not force and _db_status_cache is not None:
            cached_dsn, cached_active, expires_at = _db_status_cache
            if cached_dsn == dsn and now < expires_at:
                _publish_source("local_db" if cached_active else "public_api", dsn if cached_active else None)
                return cached_active

    active = mb_db.is_active(dsn)
    with _db_lock:
        if _resolved_dsn() != dsn:
            # A slow probe of an old configuration must not publish over a newer one.
            raise MusicBrainzError("La configuración del catálogo cambió. Inténtalo de nuevo.", 503,
                                   "CATALOG_UNAVAILABLE")
        _db_status_cache = (dsn, active, time.monotonic() + _DB_CHECK_TTL)
        _publish_source("local_db" if active else "public_api", dsn if active else None)
    return active


def active_source() -> str:
    pinned = _pinned_catalog.get()
    if pinned is not None:
        return pinned[0]
    return "local_db" if is_local_db_active() else "public_api"


def _mark_local_db_inactive(dsn: str) -> bool:
    global _db_status_cache
    with _db_lock:
        if _resolved_dsn() != dsn or (_db_status_cache is not None and _db_status_cache[0] != dsn):
            return False
        _db_status_cache = (dsn, False, time.monotonic() + _DB_CHECK_TTL)
        _publish_source("public_api")
        return True


def _publish_public_fallback(dsn: str) -> None:
    """Publish the source actually used, unless configuration has moved on."""
    with _db_lock:
        if _resolved_dsn() != dsn:
            raise MusicBrainzError("La configuración del catálogo cambió. Inténtalo de nuevo.", 503,
                                   "CATALOG_UNAVAILABLE")
        _publish_source("public_api")


def reset_source_cache() -> None:
    """Limpia el estado en caché de la comprobación de base local (útil en pruebas)."""
    global _db_status_cache, _last_logged_source, _active_local_identity, _source_epoch
    with _db_lock:
        _db_status_cache = None
        _last_logged_source = None
        _active_local_identity = None
        _source_epoch += 1
    mb_db.reset_connection()


def _map_pg_error(error: psycopg.Error) -> MusicBrainzError:
    sqlstate = getattr(error, "sqlstate", None) or ""
    message = str(error).lower()
    if sqlstate == "57014" or "statement timeout" in message or "timeout expired" in message:
        return MusicBrainzError(
            "La consulta al catálogo musical tardó demasiado. Inténtalo de nuevo.",
            503,
            "CATALOG_TIMEOUT",
        )
    return MusicBrainzError(
        "El catálogo musical no está disponible temporalmente.",
        503,
        "CATALOG_UNAVAILABLE",
    )


def _with_local_fallback(db_fn, api_fn):
    pinned = _pinned_catalog.get()
    if pinned is not None:
        try:
            return api_fn() if pinned[0] == "public_api" else db_fn(pinned[1])
        except psycopg.Error as error:
            raise PinnedCatalogError("El catálogo seleccionado no está disponible.", 503,
                                     "CATALOG_UNAVAILABLE") from error
        except MusicBrainzError as error:
            if error.status == 404 or error.code == "TFIDF_LOCAL_CATALOG_REQUIRED":
                raise
            raise PinnedCatalogError("El catálogo seleccionado no está disponible.", 503,
                                     "CATALOG_UNAVAILABLE") from error
        except (ValueError, TypeError, KeyError, IndexError, AttributeError) as error:
            raise PinnedCatalogError("El catálogo seleccionado devolvió datos inválidos.", 503,
                                     "CATALOG_UNAVAILABLE") from error
    dsn = _resolved_dsn()
    allow_fallback = get_settings().allow_public_api_fallback
    if dsn and is_local_db_active():
        if _resolved_dsn() != dsn:
            raise MusicBrainzError("La configuración del catálogo cambió. Inténtalo de nuevo.", 503,
                                   "CATALOG_UNAVAILABLE")
        try:
            return db_fn(dsn)
        except psycopg.Error as error:
            if not allow_fallback:
                raise _map_pg_error(error) from error
            logger.warning("Falló la consulta a la base local de MusicBrainz; cambiando a la API pública.")
            if _mark_local_db_inactive(dsn) is False:
                raise MusicBrainzError("La configuración del catálogo cambió. Inténtalo de nuevo.", 503,
                                       "CATALOG_UNAVAILABLE") from error
    elif not allow_fallback:
        raise MusicBrainzError(
            "El catálogo musical local no está disponible temporalmente.",
            503,
            "CATALOG_UNAVAILABLE",
        )
    _publish_public_fallback(dsn)
    try:
        return api_fn()
    except (ValueError, TypeError, KeyError, IndexError, AttributeError) as error:
        raise MusicBrainzError("El catálogo musical devolvió datos inválidos.", 503,
                               "CATALOG_UNAVAILABLE") from error


def _with_local_fallback_tagged(db_fn, api_fn) -> tuple[object, str]:
    """Ejecuta `db_fn` si la DB local está activa y devuelve `(resultado, fuente)`."""
    pinned = _pinned_catalog.get()
    if pinned is not None:
        try:
            result = api_fn() if pinned[0] == "public_api" else db_fn(pinned[1])
            return result, pinned[0]
        except psycopg.Error as error:
            raise PinnedCatalogError("El catálogo seleccionado no está disponible.", 503,
                                     "CATALOG_UNAVAILABLE") from error
        except MusicBrainzError as error:
            if error.status == 404 or error.code == "TFIDF_LOCAL_CATALOG_REQUIRED":
                raise
            raise PinnedCatalogError("El catálogo seleccionado no está disponible.", 503,
                                     "CATALOG_UNAVAILABLE") from error
        except (ValueError, TypeError, KeyError, IndexError, AttributeError) as error:
            raise PinnedCatalogError("El catálogo seleccionado devolvió datos inválidos.", 503,
                                     "CATALOG_UNAVAILABLE") from error
    dsn = _resolved_dsn()
    allow_fallback = get_settings().allow_public_api_fallback
    if dsn and is_local_db_active():
        if _resolved_dsn() != dsn:
            raise MusicBrainzError("La configuración del catálogo cambió. Inténtalo de nuevo.", 503,
                                   "CATALOG_UNAVAILABLE")
        try:
            return db_fn(dsn), "local_db"
        except psycopg.Error as error:
            if not allow_fallback:
                raise _map_pg_error(error) from error
            logger.warning("Falló la consulta a la base local de MusicBrainz; cambiando a la API pública.")
            if _mark_local_db_inactive(dsn) is False:
                raise MusicBrainzError("La configuración del catálogo cambió. Inténtalo de nuevo.", 503,
                                       "CATALOG_UNAVAILABLE") from error
    elif not allow_fallback:
        raise MusicBrainzError(
            "El catálogo musical local no está disponible temporalmente.",
            503,
            "CATALOG_UNAVAILABLE",
        )
    _publish_public_fallback(dsn)
    try:
        return api_fn(), "public_api"
    except (ValueError, TypeError, KeyError, IndexError, AttributeError) as error:
        raise MusicBrainzError("El catálogo musical devolvió datos inválidos.", 503,
                               "CATALOG_UNAVAILABLE") from error


def _get(path: str, **params) -> dict:
    global _last_request
    # ponytail: candado global para respetar 1 petición/s de la API pública;
    # solo aplica cuando se usa el respaldo de la API pública.
    visited = set()
    for _hop in range(4):
        if path in visited:
            raise MusicBrainzError("La redirección del catálogo es inválida.", 503, "CATALOG_UNAVAILABLE")
        visited.add(path)
        response = _get_once(path, params)
        if response.status_code not in (301, 302, 307, 308):
            break
        location = response.headers.get("location")
        try:
            target = response.url.join(location) if location else None
            origin = httpx.URL(API)
            if (target is None or target.scheme != origin.scheme or target.host != origin.host or
                    target.port != origin.port or target.username or target.password or
                    not target.path.startswith("/ws/2/")):
                raise ValueError("invalid redirect")
            path = str(target)
        except (ValueError, httpx.InvalidURL) as error:
            raise MusicBrainzError("La redirección del catálogo es inválida.", 503, "CATALOG_UNAVAILABLE") from error
    else:
        raise MusicBrainzError("La redirección del catálogo excedió el límite.", 503, "CATALOG_UNAVAILABLE")
    if response.status_code == 404:
        raise MusicBrainzError("No se encontró la entidad solicitada en MusicBrainz.", 404, "NOT_FOUND")
    if response.status_code != 200:
        raise MusicBrainzError(
            "MusicBrainz no respondió correctamente. Inténtalo de nuevo.",
            503,
            "CATALOG_UNAVAILABLE",
        )
    try:
        payload = response.json()
    except ValueError as error:
        raise MusicBrainzError(
            "MusicBrainz no respondió correctamente. Inténtalo de nuevo.",
            503,
            "CATALOG_UNAVAILABLE",
        ) from error
    if not isinstance(payload, dict):
        raise MusicBrainzError(
            "MusicBrainz no respondió correctamente. Inténtalo de nuevo.",
            503,
            "CATALOG_UNAVAILABLE",
        )
    return payload


def _get_once(path: str, params: dict):
    global _last_request
    with _lock:
        # MusicBrainz responde 503 cuando está saturado aunque se respete el límite: reintento con espera creciente.
        # Los 503 son intermitentes (~1 de cada 5 a 1 petición/s), así que esperas cortas pierden menos tiempo.
        for delay in (1.05, 1.5, 2.5, 4):
            wait = _last_request + delay - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            try:
                response = _client.get(path, params={**params, "fmt": "json"})
            except httpx.TimeoutException as error:
                raise MusicBrainzError(
                    "La consulta al catálogo musical tardó demasiado. Inténtalo de nuevo.",
                    503,
                    "CATALOG_TIMEOUT",
                ) from error
            except httpx.HTTPError as error:
                raise MusicBrainzError(
                    "No se pudo conectar con MusicBrainz. Inténtalo de nuevo.",
                    503,
                    "CATALOG_UNAVAILABLE",
                ) from error
            finally:
                _last_request = time.monotonic()
            if response.status_code != 503:
                break
    return response


def _quote(value: str) -> str:
    """Frase literal para la sintaxis Lucene de MusicBrainz."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _tags(entity: dict) -> dict[str, int]:
    return {t["name"]: t["count"] for t in entity.get("tags") or [] if t.get("count", 0) > 0}


def _tags_list(entity: dict) -> list[dict]:
    items = [
        {"name": t["name"], "count": int(t["count"])}
        for t in entity.get("tags") or []
        if t.get("name") and int(t.get("count", 0)) > 0
    ]
    items.sort(key=lambda item: (-item["count"], item["name"]))
    return items[:25]


def _artist_credits(entity: dict) -> tuple[str, str | None, list[dict]]:
    credits = entity.get("artist-credit") or []
    parts: list[str] = []
    artists: list[dict] = []
    for credit in credits:
        if not isinstance(credit, dict):
            continue
        artist_obj = credit.get("artist") if isinstance(credit.get("artist"), dict) else {}
        name = credit.get("name") or artist_obj.get("name") or ""
        join_phrase = credit.get("joinphrase") or ""
        if name:
            parts.append(name + join_phrase)
        artist_id = artist_obj.get("id")
        if artist_id:
            artists.append({
                "artistMbid": str(artist_id).lower(),
                "name": name or artist_obj.get("name") or "",
                "joinPhrase": join_phrase,
            })
    full_credit = "".join(parts)
    primary_mbid = artists[0]["artistMbid"] if artists else None
    return full_credit, primary_mbid, artists


def _parse_year(date_str: str | None) -> int | None:
    if not date_str or len(date_str) < 4:
        return None
    head = date_str[:4]
    return int(head) if head.isdigit() else None


def _release_matches(release: dict) -> bool:
    """Lanzamiento oficial de tipo single, EP o álbum, sin ningún tipo secundario."""
    group = release.get("release-group") or {}
    status = (release.get("status") or "").casefold()
    primary_type = (group.get("primary-type") or "").casefold()
    return status == _ALLOWED_RELEASE_STATUS and primary_type in _ALLOWED_RELEASE_TYPES and not group.get("secondary-types")


def _has_release_metadata(releases: list[dict]) -> bool:
    return any("status" in release or "release-group" in release for release in releases)


def _allowed_api_recording(recording: dict) -> bool:
    # Sin lanzamientos o sin sus datos no se puede comprobar que sea oficial: se descarta.
    return any(_release_matches(release) for release in recording.get("releases") or [])


def _song(recording: dict) -> dict:
    credit = "".join(c["name"] + c.get("joinphrase", "") for c in recording.get("artist-credit", []))
    releases = recording.get("releases") or []
    preferred = next((release for release in releases if _release_matches(release)), None)
    if preferred is None and releases and not _has_release_metadata(releases):
        preferred = releases[0]
    song = {
        "id": recording["id"],
        "title": recording["title"],
        "artist": credit,
        "release": preferred["title"] if preferred else None,
        "duration": recording.get("length"),
        "comment": recording.get("disambiguation") or None,
    }
    if preferred:
        release_id = preferred.get("id")
        release_group_id = (preferred.get("release-group") or {}).get("id")
        if release_id:
            song["releaseMbid"] = release_id
        if release_group_id:
            song["releaseGroupMbid"] = release_group_id
    return song


def _search_api(title: str, artist: str) -> list[dict]:
    terms = " AND ".join(f"{field}:{_quote(value)}" for field, value in (("recording", title), ("artist", artist)) if value)
    if not terms:
        return []
    query = f"{terms} AND {_SEARCH_RELEASE_FILTER}"
    # Se piden 100 (misma petición) porque los directos y recopilatorios se descartan después.
    songs = [_song(r) for r in _get("/recording", query=query, limit=100)["recordings"] if _allowed_api_recording(r)][:20]
    if songs or not can_fuzz(title, artist):
        return songs
    query = fuzzy_query(title, artist)
    if not query:
        return []
    # MusicBrainz caps a single response at 100; don't paginate/retry broader
    # queries. _get retains the existing rate limiting and error semantics.
    candidates = [
        _song(r)
        for r in _get("/recording", query=f"{query} AND {_SEARCH_RELEASE_FILTER}", limit=100)["recordings"]
        if _allowed_api_recording(r)
    ]
    return rank_candidates(candidates, title, artist)


def search(title: str, artist: str) -> list[dict]:
    return _with_local_fallback(
        lambda dsn: mb_db.search(dsn, title, artist),
        lambda: _search_api(title, artist),
    )


# ---------------------------------------------------------------------------
# Catálogo unificado T02 (con respaldo en API pública ws/2)
# ---------------------------------------------------------------------------


def _api_recording_summary(recording: dict) -> dict:
    artist_name, artist_mbid, _ = _artist_credits(recording)
    releases = recording.get("releases") or []
    preferred = next((rel for rel in releases if _release_matches(rel)), None) or (releases[0] if releases else None)
    release_mbid = str(preferred["id"]).lower() if preferred and preferred.get("id") else None
    rg_id = (preferred.get("release-group") or {}).get("id") if preferred else None
    rg_mbid = str(rg_id).lower() if rg_id else None
    return {
        "entityType": "recording",
        "recordingMbid": str(recording["id"]).lower(),
        "title": recording.get("title") or "",
        "artistName": artist_name,
        "artistMbid": artist_mbid,
        "durationMs": recording.get("length"),
        "comment": recording.get("disambiguation") or None,
        "releaseTitle": preferred.get("title") if preferred else None,
        "releaseMbid": release_mbid,
        "releaseGroupMbid": rg_mbid,
        "coverReleaseMbid": release_mbid,
        "coverReleaseGroupMbid": rg_mbid,
    }


def _api_artist_summary(artist: dict, *, cover_rg_mbid: str | None = None) -> dict:
    life_span = artist.get("life-span") or {}
    area_obj = artist.get("area") or {}
    return {
        "entityType": "artist",
        "artistMbid": str(artist["id"]).lower(),
        "name": artist.get("name") or "",
        "sortName": artist.get("sort-name") or None,
        "type": artist.get("type") or None,
        "country": artist.get("country") or None,
        "area": area_obj.get("name") or None,
        "beginYear": _parse_year(life_span.get("begin")),
        "endYear": _parse_year(life_span.get("end")),
        "ended": bool(life_span.get("ended")),
        "comment": artist.get("disambiguation") or None,
        "coverReleaseMbid": None,
        "coverReleaseGroupMbid": cover_rg_mbid,
    }


def _api_album_summary(rg: dict) -> dict:
    artist_name, artist_mbid, _ = _artist_credits(rg)
    releases = rg.get("releases") or []
    preferred = next((rel for rel in releases if (rel.get("status") or "").casefold() == "official"), None) or (
        releases[0] if releases else None
    )
    rep_release = str(preferred["id"]).lower() if preferred and preferred.get("id") else None
    rg_mbid = str(rg["id"]).lower()
    return {
        "entityType": "release-group",
        "releaseGroupMbid": rg_mbid,
        "title": rg.get("title") or "",
        "artistName": artist_name,
        "artistMbid": artist_mbid,
        "primaryType": rg.get("primary-type") or None,
        "secondaryTypes": list(rg.get("secondary-types") or []),
        "firstReleaseDate": rg.get("first-release-date") or None,
        "comment": rg.get("disambiguation") or None,
        "representativeReleaseMbid": rep_release,
        "coverReleaseMbid": rep_release,
        "coverReleaseGroupMbid": rg_mbid,
    }


def _catalog_search_api(
    entity_type: str,
    q: str,
    artist: str,
    limit: int,
    offset: int,
    official_only: bool,
) -> tuple[list[dict], bool]:
    if entity_type == "recording":
        terms = " AND ".join(
            f"{field}:{_quote(val)}" for field, val in (("recording", q), ("artist", artist)) if val
        )
        if not terms:
            return [], False
        query = f"{terms} AND {_SEARCH_RELEASE_FILTER}" if official_only else terms
        payload = _get("/recording", query=query, limit=min(100, limit + 1), offset=offset)
        raw = payload.get("recordings") or []
        filtered = [r for r in raw if not official_only or _allowed_api_recording(r)]
        has_more = len(filtered) > limit or (offset + len(raw) < int(payload.get("count") or 0))
        return [_api_recording_summary(r) for r in filtered[:limit]], has_more

    if entity_type == "artist":
        if not q:
            return [], False
        payload = _get("/artist", query=f"artist:{_quote(q)}", limit=min(100, limit + 1), offset=offset)
        raw = payload.get("artists") or []
        has_more = len(raw) > limit or (offset + len(raw) < int(payload.get("count") or 0))
        return [_api_artist_summary(a) for a in raw[:limit]], has_more

    if entity_type == "album":
        terms = " AND ".join(
            f"{field}:{_quote(val)}" for field, val in (("releasegroup", q), ("artist", artist)) if val
        )
        if not terms:
            return [], False
        query = f"{terms} AND (primarytype:album OR primarytype:ep OR primarytype:single)" if official_only else terms
        payload = _get("/release-group", query=query, limit=min(100, limit + 1), offset=offset)
        raw = payload.get("release-groups") or []
        filtered = [rg for rg in raw if not official_only or not rg.get("secondary-types")]
        has_more = len(filtered) > limit or (offset + len(raw) < int(payload.get("count") or 0))
        return [_api_album_summary(rg) for rg in filtered[:limit]], has_more

    raise MusicBrainzError("Tipo de entidad de catálogo no soportado.", 400, "INVALID_ENTITY_TYPE")


def catalog_search(
    entity_type: str,
    q: str = "",
    artist: str = "",
    limit: int = 20,
    offset: int = 0,
    official_only: bool = False,
) -> tuple[list[dict], bool, str]:
    """Búsqueda unificada de grabaciones, artistas o álbumes (release-group) con paginación."""
    if entity_type == "recording":
        db_fn = lambda dsn: mb_db.search_recordings(dsn, q, artist, limit=limit, offset=offset, official_only=official_only)
    elif entity_type == "artist":
        db_fn = lambda dsn: mb_db.search_artists(dsn, q, limit=limit, offset=offset)
    elif entity_type == "album":
        db_fn = lambda dsn: mb_db.search_albums(dsn, q, artist, limit=limit, offset=offset, official_only=official_only)
    else:
        raise MusicBrainzError("Tipo de entidad de catálogo no soportado.", 400, "INVALID_ENTITY_TYPE")

    (items, has_more), source = _with_local_fallback_tagged(
        db_fn,
        lambda: _catalog_search_api(entity_type, q, artist, limit, offset, official_only),
    )
    return items, has_more, source


def _recording_summary_api(mbid: str) -> dict:
    rec = _get(f"/recording/{mbid}", inc="artist-credits+releases+release-groups")
    return _api_recording_summary(rec)


def catalog_recording_summary(mbid: str) -> dict:
    """Resolución ligera de grabación (identidad, artista principal y portada) sin tags ni listado de ediciones."""

    def db_fn(dsn: str) -> dict:
        summary = mb_db.recording_summary(dsn, mbid)
        if summary is None:
            raise MusicBrainzError("La canción indicada no existe en el catálogo musical.", 404, "NOT_FOUND")
        return summary

    summary, source = _with_local_fallback_tagged(db_fn, lambda: _recording_summary_api(mbid))
    return {**summary, "source": source}


def _recording_detail_api(mbid: str) -> dict:
    rec = _get(f"/recording/{mbid}", inc="artist-credits+tags+releases+release-groups+isrcs")
    artist_name, primary_artist_mbid, artists = _artist_credits(rec)
    releases = []
    seen_releases: set[str] = set()
    cover_release_mbid = None
    cover_rg_mbid = None
    for rel in rec.get("releases") or []:
        rg = rel.get("release-group") or {}
        rel_id = str(rel["id"]).lower() if rel.get("id") else None
        rg_id = str(rg["id"]).lower() if rg.get("id") else None
        if not rel_id or not rg_id or rel_id in seen_releases:
            continue
        seen_releases.add(rel_id)
        if cover_release_mbid is None and (rel.get("status") or "").casefold() == "official":
            cover_release_mbid = rel_id
            cover_rg_mbid = rg_id
        releases.append({
            "releaseMbid": rel_id,
            "releaseGroupMbid": rg_id,
            "title": rel.get("title") or "",
            "releaseGroupTitle": rg.get("title") or rel.get("title") or "",
            "primaryType": rg.get("primary-type") or None,
            "status": rel.get("status") or None,
            "date": rel.get("date") or None,
        })
        if len(releases) >= 30:
            break
    if cover_release_mbid is None and releases:
        cover_release_mbid = releases[0]["releaseMbid"]
        cover_rg_mbid = releases[0]["releaseGroupMbid"]
    return {
        "entityType": "recording",
        "recordingMbid": str(rec["id"]).lower(),
        "title": rec.get("title") or "",
        "artistName": artist_name,
        "artistMbid": primary_artist_mbid,
        "artists": artists,
        "durationMs": rec.get("length"),
        "comment": rec.get("disambiguation") or None,
        "isrc": list(rec.get("isrcs") or [])[:20],
        "tags": _tags_list(rec),
        "releases": releases,
        "coverReleaseMbid": cover_release_mbid,
        "coverReleaseGroupMbid": cover_rg_mbid,
    }


def catalog_recording_detail(mbid: str) -> dict:
    def db_fn(dsn: str) -> dict:
        detail = mb_db.recording_detail(dsn, mbid)
        if detail is None:
            raise MusicBrainzError("La canción indicada no existe en el catálogo musical.", 404, "NOT_FOUND")
        return detail

    detail, source = _with_local_fallback_tagged(db_fn, lambda: _recording_detail_api(mbid))
    return {**detail, "source": source}


def _artist_summary_api(mbid: str) -> dict:
    art = _get(f"/artist/{mbid}", inc="release-groups")
    groups = art.get("release-groups") or []
    preferred = next(
        (rg for rg in groups if (rg.get("primary-type") or "").casefold() == "album" and rg.get("id")),
        None,
    ) or next((rg for rg in groups if rg.get("id")), None)
    cover_rg = str(preferred["id"]).lower() if preferred else None
    return _api_artist_summary(art, cover_rg_mbid=cover_rg)


def catalog_artist_summary(mbid: str) -> dict:
    """Resolución ligera de artista (identidad y portada) sin discografía, grabaciones ni relaciones."""

    def db_fn(dsn: str) -> dict:
        summary = mb_db.artist_summary(dsn, mbid)
        if summary is None:
            raise MusicBrainzError("El artista indicado no existe en el catálogo musical.", 404, "NOT_FOUND")
        return summary

    summary, source = _with_local_fallback_tagged(db_fn, lambda: _artist_summary_api(mbid))
    return {**summary, "source": source}


def _artist_detail_api(mbid: str) -> dict:
    art = _get(f"/artist/{mbid}", inc="tags+release-groups+recordings+artist-rels")
    canonical_mbid = str(art["id"]).lower()
    life_span = art.get("life-span") or {}
    area_obj = art.get("area") or {}
    albums = [
        {
            **_api_album_summary(rg),
            "artistName": art.get("name") or "",
            "artistMbid": canonical_mbid,
        }
        for rg in (art.get("release-groups") or [])[:24]
    ]
    top_recordings = [
        {
            **_api_recording_summary(rec),
            "artistName": art.get("name") or "",
            "artistMbid": canonical_mbid,
        }
        for rec in (art.get("recordings") or [])[:20]
    ]
    relations = []
    for rel in (art.get("relations") or [])[:24]:
        target = rel.get("artist")
        if not isinstance(target, dict) or not target.get("id"):
            continue
        relations.append({
            "type": rel.get("type") or "related",
            "direction": rel.get("direction") or "forward",
            "targetType": "artist",
            "targetMbid": str(target["id"]).lower(),
            "targetName": target.get("name") or "",
        })
    cover_rg = albums[0]["releaseGroupMbid"] if albums else None
    return {
        "entityType": "artist",
        "artistMbid": canonical_mbid,
        "name": art.get("name") or "",
        "sortName": art.get("sort-name") or None,
        "type": art.get("type") or None,
        "country": art.get("country") or None,
        "area": area_obj.get("name") or None,
        "beginYear": _parse_year(life_span.get("begin")),
        "endYear": _parse_year(life_span.get("end")),
        "ended": bool(life_span.get("ended")),
        "comment": art.get("disambiguation") or None,
        "tags": _tags_list(art),
        "albums": albums,
        "topRecordings": top_recordings,
        "relations": relations,
        "coverReleaseMbid": None,
        "coverReleaseGroupMbid": cover_rg,
    }


def catalog_artist_detail(mbid: str) -> dict:
    def db_fn(dsn: str) -> dict:
        detail = mb_db.artist_detail(dsn, mbid)
        if detail is None:
            raise MusicBrainzError("El artista indicado no existe en el catálogo musical.", 404, "NOT_FOUND")
        return detail

    detail, source = _with_local_fallback_tagged(db_fn, lambda: _artist_detail_api(mbid))
    return {**detail, "source": source}


def _album_detail_api(mbid: str) -> dict:
    rg = _get(f"/release-group/{mbid}", inc="artist-credits+tags+releases")
    canonical_rg = str(rg["id"]).lower()
    artist_name, primary_artist_mbid, artists = _artist_credits(rg)
    releases = []
    seen_releases: set[str] = set()
    representative = None
    for rel in rg.get("releases") or []:
        if not rel.get("id"):
            continue
        rel_mbid = str(rel["id"]).lower()
        if rel_mbid in seen_releases:
            continue
        seen_releases.add(rel_mbid)
        entry = {
            "releaseMbid": rel_mbid,
            "title": rel.get("title") or rg.get("title") or "",
            "status": rel.get("status") or None,
            "date": rel.get("date") or None,
            "country": rel.get("country") or None,
            "trackCount": int(rel.get("track-count") or 0),
            "comment": rel.get("disambiguation") or None,
        }
        if representative is None and (entry["status"] or "").casefold() == "official":
            representative = entry
        releases.append(entry)
        if len(releases) >= 30:
            break
    if representative is None and releases:
        representative = releases[0]

    tracks = []
    if representative is not None:
        try:
            rel_full = _get(f"/release/{representative['releaseMbid']}", inc="recordings+artist-credits")
            for medium in rel_full.get("media") or []:
                disc_no = int(medium.get("position") or 1)
                for tr in medium.get("tracks") or []:
                    rec = tr.get("recording") or {}
                    rec_id = rec.get("id")
                    if not rec_id:
                        continue
                    tr_artist, tr_artist_mbid, _ = _artist_credits(tr if tr.get("artist-credit") else rec)
                    pos = int(tr.get("position") or len(tracks) + 1)
                    tracks.append({
                        "recordingMbid": str(rec_id).lower(),
                        "title": tr.get("title") or rec.get("title") or "",
                        "artistName": tr_artist or artist_name,
                        "artistMbid": tr_artist_mbid or primary_artist_mbid,
                        "durationMs": tr.get("length") or rec.get("length"),
                        "discNumber": disc_no,
                        "position": pos,
                        "trackNumber": str(tr.get("number") or pos),
                    })
        except MusicBrainzError:
            tracks = []

    return {
        "entityType": "release-group",
        "releaseGroupMbid": canonical_rg,
        "title": rg.get("title") or "",
        "artistName": artist_name,
        "artistMbid": primary_artist_mbid,
        "artists": artists,
        "primaryType": rg.get("primary-type") or None,
        "secondaryTypes": list(rg.get("secondary-types") or []),
        "firstReleaseDate": rg.get("first-release-date") or None,
        "comment": rg.get("disambiguation") or None,
        "tags": _tags_list(rg),
        "representativeRelease": representative,
        "releases": releases,
        "tracks": tracks,
        "coverReleaseMbid": representative["releaseMbid"] if representative else None,
        "coverReleaseGroupMbid": canonical_rg,
    }


def catalog_album_detail(mbid: str) -> dict:
    def db_fn(dsn: str) -> dict:
        detail = mb_db.album_detail(dsn, mbid)
        if detail is None:
            raise MusicBrainzError("El álbum indicado no existe en el catálogo musical.", 404, "NOT_FOUND")
        return detail

    detail, source = _with_local_fallback_tagged(db_fn, lambda: _album_detail_api(mbid))
    return {**detail, "source": source}


def _cover_target_api(entity_type: str, mbid: str) -> dict[str, str | None]:
    canonical = mbid.lower()
    if entity_type == "release-group":
        return {"releaseMbid": None, "releaseGroupMbid": canonical}
    if entity_type == "recording":
        try:
            rec = _get(f"/recording/{canonical}", inc="releases")
        except MusicBrainzError as error:
            if error.status == 404:
                return {"releaseMbid": None, "releaseGroupMbid": None}
            raise
        releases = rec.get("releases") or []
        preferred = next((rel for rel in releases if (rel.get("status") or "").casefold() == "official"), None) or (
            releases[0] if releases else None
        )
        return {
            "releaseMbid": str(preferred["id"]).lower() if preferred and preferred.get("id") else None,
            "releaseGroupMbid": None,
        }
    if entity_type == "artist":
        try:
            payload = _get("/release-group", artist=canonical, type="album|ep", limit=10)
        except MusicBrainzError as error:
            if error.status == 404:
                return {"releaseMbid": None, "releaseGroupMbid": None}
            raise
        groups = payload.get("release-groups") or []
        preferred = next((rg for rg in groups if (rg.get("primary-type") or "").casefold() == "album"), None) or (
            groups[0] if groups else None
        )
        return {
            "releaseMbid": None,
            "releaseGroupMbid": str(preferred["id"]).lower() if preferred and preferred.get("id") else None,
        }
    return {"releaseMbid": None, "releaseGroupMbid": None}


def catalog_cover_target(entity_type: str, mbid: str) -> dict[str, str | None]:
    target, _source = _with_local_fallback_tagged(
        lambda dsn: mb_db.cover_target(dsn, entity_type, mbid),
        lambda: _cover_target_api(entity_type, mbid),
    )
    return target


@lru_cache(maxsize=2048)
def _artist_tags(mbid: str) -> dict[str, int]:
    return _tags(_get(f"/artist/{mbid}", inc="tags"))


def _recording_profile_api(mbid: str) -> tuple[dict, dict[str, int], str | None]:
    recording = _get(f"/recording/{mbid}", inc="artist-credits+tags+releases")
    tags = _tags(recording)
    credits = recording.get("artist-credit", [])
    artist_id = credits[0]["artist"]["id"] if credits else None
    if artist_id:
        tags_for_artist = (getattr(_artist_tags, "__wrapped__", _artist_tags)(artist_id)
                           if catalog_is_pinned() else _artist_tags(artist_id))
        for name, count in tags_for_artist.items():
            tags[name] = tags.get(name, 0) + count
    return _song(recording), tags, artist_id


def _recording_profile_db(dsn: str, mbid: str) -> tuple[dict, dict[str, int], str | None]:
    profile = mb_db.recording_profile(dsn, mbid)
    if profile is None:
        raise MusicBrainzError("No se encontró la canción en MusicBrainz.", 404, "NOT_FOUND")
    return profile


@lru_cache(maxsize=2048)
def recording_profile(mbid: str) -> tuple[dict, dict[str, int], str | None]:
    """(canción, etiquetas de la grabación + de su artista principal, id del artista).

    Las grabaciones suelen tener pocas etiquetas; las del artista dan más contexto.
    """
    return _with_local_fallback(
        lambda dsn: _recording_profile_db(dsn, mbid),
        lambda: _recording_profile_api(mbid),
    )


def _recording_tag_sources_api(mbid: str) -> list[tuple[dict[str, str], list[str]]]:
    rec = _get(f"/recording/{mbid}", inc="artist-credits+tags+releases+release-groups")
    own = _tags(rec)
    if own:
        return [({"type": "recording", "id": str(rec["id"]), "name": rec["title"]}, list(own))]
    sources = []
    albums = {
        group["id"] for release in rec.get("releases") or []
        if (release.get("status") or "").casefold() == "official"
        and (group := release.get("release-group")) and group.get("primary-type") == "Album" and group.get("id")
    }
    _, artist_id, _ = _artist_credits(rec)
    for kind, endpoint, entity_id, name_key in (
        ("album", "release-group", min(albums, default=None), "title"),
        ("artist", "artist", artist_id, "name"),
    ):
        if entity_id:
            try:
                entity = _get(f"/{endpoint}/{entity_id}", inc="tags")
            except MusicBrainzError as error:
                if error.status == 404:
                    continue
                raise
            tags = _tags(entity)
            if tags:
                sources.append(({"type": kind, "id": str(entity["id"]), "name": entity[name_key]},
                                sorted(tags, key=lambda tag: (-tags[tag], tag))[:50]))
    return sources


def recording_tag_sources(mbid: str) -> list[tuple[dict[str, str], list[str]]]:
    return _with_local_fallback(
        lambda dsn: mb_db.recording_tag_sources(dsn, mbid),
        lambda: _recording_tag_sources_api(mbid),
    )


def resolve_recording_ids(ids: set[str], *, fallback_ids: set[str] | None = None) -> dict[str, str]:
    """Resolve redirects in bulk locally; bound the serial public API fallback."""
    if not ids:
        return {}

    def public():
        required = ids if fallback_ids is None else ids & fallback_ids
        if len(required) > 4:
            raise MusicBrainzError("Resolver más de cuatro exclusiones requiere un catálogo local disponible.", 503,
                                    "TFIDF_LOCAL_CATALOG_REQUIRED")
        resolved = {mbid: mbid for mbid in ids - required}
        for mbid in required:
            try:
                # Identity must be fresh across catalogue merges and failover.
                payload = _get(f"/recording/{mbid}")
                resolved[mbid] = str(UUID(payload["id"]))
            except MusicBrainzError as exc:
                if exc.status != 404:
                    raise
                resolved[mbid] = mbid
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                raise MusicBrainzError("No se pudo verificar la identidad de una grabación.", 503,
                                       "CATALOG_UNAVAILABLE") from exc
        return resolved

    return _with_local_fallback(lambda dsn: mb_db.resolve_recording_ids(dsn, ids), public)


@lru_cache(maxsize=4096)
def recording_check(mbid: str) -> tuple[bool, bool, dict]:
    """(es explícita, tiene un lanzamiento oficial single/EP/álbum sin tipos secundarios, ese disco), en una consulta.

    Para lo explícito solo cuentan las etiquetas y la nota de la grabación; sin marca se permite.
    El disco ({release, releaseMbid, releaseGroupMbid}, vacío si no es oficial) sirve para la portada.
    Los fallos se propagan para que el filtro nunca se salte en silencio si la fuente no responde.
    """
    def local(dsn):
        metadata = mb_db.recording_content_metadata(dsn, mbid)
        if metadata is None:
            raise MusicBrainzError("No se pudo verificar el contenido de la grabación.", 404, "NOT_FOUND")
        comment, tags, official, release = metadata
        return explicit_metadata(comment, tags), official, release

    def remote():
        recording = _get(f"/recording/{mbid}", inc="tags+releases+release-groups")
        official = _allowed_api_recording(recording)
        song = _song({"id": mbid, "title": "", **recording}) if official else {}
        release = {key: song[key] for key in ("release", "releaseMbid", "releaseGroupMbid") if song.get(key)}
        return explicit_metadata(recording.get("disambiguation"), _tags(recording)), official, release

    return _with_local_fallback(local, remote)


def _artists_by_tags_api(top_tags: tuple[str, ...]) -> list[tuple[dict, dict[str, int]]]:
    query = " OR ".join(f"tag:{_quote(tag)}" for tag in top_tags)
    return [({"id": a["id"], "name": a["name"]}, _tags(a)) for a in _get("/artist", query=query, limit=100)["artists"]]


@lru_cache(maxsize=512)
def artists_by_tags(top_tags: tuple[str, ...]) -> list[tuple[dict, dict[str, int]]]:
    """Hasta 100 artistas con alguna de las etiquetas, cada uno con su perfil completo de etiquetas."""
    return _with_local_fallback(
        lambda dsn: mb_db.artists_by_tags(dsn, top_tags),
        lambda: _artists_by_tags_api(top_tags),
    )


def _album_tracks_api(artist_id: str) -> list[dict]:
    query = f"arid:{artist_id} AND {_SEARCH_RELEASE_FILTER} AND NOT comment:live"
    tracks, seen = [], set()
    for recording in _get("/recording", query=query, limit=15)["recordings"]:
        if recording["id"] not in seen and _allowed_api_recording(recording):
            seen.add(recording["id"])
            tracks.append(_song(recording))
    return tracks


@lru_cache(maxsize=2048)
def album_tracks(artist_id: str) -> list[dict]:
    """Grabaciones de singles, EPs y álbumes oficiales sin tipos secundarios, conservando versiones para filtrar contenido.

    El consumidor deduplica títulos después de comprobar qué versión es elegible.
    """
    return _with_local_fallback(
        lambda dsn: mb_db.album_tracks(dsn, artist_id),
        lambda: _album_tracks_api(artist_id),
    )


Scored = dict[str, tuple[dict, float]]  # {id de artista: (artista, puntuación 0-1)}
SimilarSong = tuple[dict, float, str]  # (canción, puntuación 0-1, id del artista principal)


def _normalized(counts: dict[str, float], names: dict[str, str]) -> Scored:
    top = max(counts.values(), default=0) or 1
    return {i: ({"id": i, "name": names[i]}, round(c / top, 3)) for i, c in counts.items()}


def _optional(source, empty):
    """Las señales extra son opcionales: si su servicio falla, se recomienda sin ellas."""
    try:
        return source()
    except PinnedCatalogError:
        raise
    except (MusicBrainzError, httpx.HTTPError, psycopg.Error, ValueError, KeyError, TypeError, IndexError, AttributeError):
        return empty


def _collaborators_api(artist_id: str) -> Scored:
    counts, names = Counter(), {}
    credits = [c["artist"] for r in _get("/recording", artist=artist_id, inc="artist-credits", limit=100)["recordings"] for c in r.get("artist-credit", [])]
    relations = [r["artist"] for r in _get(f"/artist/{artist_id}", inc="artist-rels").get("relations", []) if r["type"] in ("member of band", "collaboration")]
    for artist in credits + relations:
        if artist["id"] != artist_id:
            counts[artist["id"]] += 1
            names[artist["id"]] = artist["name"]
    return _normalized(counts, names)


def _collaborators_db(dsn: str, artist_id: str) -> Scored:
    counts, names = mb_db.collaborators(dsn, artist_id)
    return _normalized(counts, names)


@lru_cache(maxsize=1024)
def _collaborators(artist_id: str) -> Scored:
    return _with_local_fallback(
        lambda dsn: _collaborators_db(dsn, artist_id),
        lambda: _collaborators_api(artist_id),
    )


def collaborators(artist_id: str) -> Scored:
    """Artistas que comparten créditos en grabaciones (featurings) o son miembros/colaboradores.

    ponytail: collaborators y versions no pasan por el filtro de lanzamientos oficiales; solo puntúan
    artistas, y las canciones que se muestran salen de album_tracks, que ya viene filtrado.
    """
    return _optional(lambda: (getattr(_collaborators, "__wrapped__", _collaborators)(artist_id)
                              if catalog_is_pinned() else _collaborators(artist_id)), {})


@lru_cache(maxsize=1024)
def _versions(title: str) -> Scored:
    counts, names = Counter(), {}
    for recording in _get("/recording", query=f"recording:{_quote(title)}", limit=100)["recordings"]:
        credits = recording.get("artist-credit") or []
        if credits and recording["title"].casefold() == title.casefold():
            counts[credits[0]["artist"]["id"]] += 1
            names[credits[0]["artist"]["id"]] = credits[0]["artist"]["name"]
    return _normalized(counts, names)


def versions(title: str) -> Scored:
    """Artistas que grabaron una canción con el mismo título (versiones), más alto si la grabaron más veces.

    Último recurso para canciones sin etiquetas ni datos en Last.fm (p. ej. corridos tradicionales):
    quien canta el mismo repertorio suele ser del mismo estilo.
    """
    return _optional(lambda: _versions(title), {})


# Last.fm: similitud colaborativa a partir de los scrobbles de sus usuarios.
def _lastfm(method: str, **params) -> dict:
    if not LASTFM_API_KEY:
        return {}
    response = httpx.get(
        "https://ws.audioscrobbler.com/2.0/",
        params={"method": method, **params, "api_key": LASTFM_API_KEY, "format": "json", "autocorrect": 1},
        headers={"User-Agent": USER_AGENT},
        timeout=8,
    )
    response.raise_for_status()
    return response.json()


@lru_cache(maxsize=1024)
def _similar_artists(artist_name: str) -> Scored:
    found = [a for a in _lastfm("artist.getsimilar", artist=artist_name, limit=100).get("similarartists", {}).get("artist", []) if a.get("mbid")]
    return {a["mbid"]: ({"id": a["mbid"], "name": a["name"]}, round(float(a["match"]), 3)) for a in found}


def similar_artists(artist_name: str) -> Scored:
    """Last.fm artist.getSimilar (match 0-1). Solo los que traen MBID, para enlazar con MusicBrainz."""
    return _optional(lambda: _similar_artists(artist_name), {})


@lru_cache(maxsize=1024)
def _similar_songs(title: str, artist: str) -> tuple[SimilarSong, ...]:
    tracks = _lastfm("track.getsimilar", track=title, artist=artist, limit=50).get("similartracks", {}).get("track", [])
    return tuple(
        ({"id": t["mbid"], "title": t["name"], "artist": t["artist"]["name"], "release": None, "duration": None, "comment": None}, round(float(t["match"]), 3), t["artist"]["mbid"])
        for t in tracks
        if t.get("mbid") and t.get("artist", {}).get("mbid")
    )


def similar_songs(song: dict) -> tuple[SimilarSong, ...]:
    """Last.fm track.getSimilar. Muchas canciones no tienen datos y devuelve vacío.

    ponytail: solo se usan las canciones que Last.fm trae con MBID de grabación y de artista;
    resolver el resto exigiría una búsqueda en MusicBrainz por canción (~1 s cada una).
    """
    return _optional(lambda: _similar_songs(song["title"], song["artist"]), ())
