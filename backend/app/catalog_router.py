"""Router FastAPI del catálogo musical unificado (T02): búsqueda paginada, fichas y portadas."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, Query

from . import musicbrainz as mb
from .auth import ServiceAPIError, verify_internal_auth

CATALOG_ENTITY_TYPES = frozenset({"recording", "artist", "album"})
COVER_ENTITY_TYPES = frozenset({"recording", "artist", "release-group"})
MAX_CATALOG_LIMIT = 50
MAX_CATALOG_OFFSET = 200

router = APIRouter(
    prefix="/api/catalog",
    tags=["catalog"],
    dependencies=[Depends(verify_internal_auth)],
)


def _validate_mbid_param(mbid: str) -> str:
    cleaned = mbid.strip()
    if len(cleaned) != 36:
        raise ServiceAPIError(400, "El identificador MBID no es válido.", "INVALID_MBID")
    try:
        parsed = UUID(cleaned)
    except ValueError as error:
        raise ServiceAPIError(400, "El identificador MBID no es válido.", "INVALID_MBID") from error
    if str(parsed) != cleaned.lower():
        raise ServiceAPIError(400, "El identificador MBID no es válido.", "INVALID_MBID")
    return cleaned.lower()


def _validate_search_inputs(entity_type: str, q: str, artist: str) -> tuple[str, str, str]:
    normalized_type = entity_type.strip().lower()
    if normalized_type not in CATALOG_ENTITY_TYPES:
        raise ServiceAPIError(
            400,
            "El parámetro type debe ser 'recording', 'artist' o 'album'.",
            "INVALID_ENTITY_TYPE",
        )

    clean_q = q.strip()
    clean_artist = artist.strip()

    if normalized_type == "artist":
        if len(clean_q) < 2 or len(clean_q) > 150:
            raise ServiceAPIError(
                400,
                "Escribe entre 2 y 150 caracteres para buscar artistas.",
                "INVALID_QUERY",
            )
        return normalized_type, clean_q, ""

    if (
        (not clean_q and not clean_artist)
        or (0 < len(clean_q) < 2)
        or (0 < len(clean_artist) < 2)
        or len(clean_q) > 150
        or len(clean_artist) > 150
    ):
        label = "álbum o artista" if normalized_type == "album" else "canción o artista"
        raise ServiceAPIError(
            400,
            f"Escribe entre 2 y 150 caracteres en {label}.",
            "INVALID_QUERY",
        )
    return normalized_type, clean_q, clean_artist


def _translate_mb_error(error: mb.MusicBrainzError) -> ServiceAPIError:
    status = error.status if error.status in (400, 404, 503) else 503
    return ServiceAPIError(status, str(error), error.code)


@router.get("/search")
def catalog_search(
    type: str = Query(default="recording"),
    q: str = Query(default=""),
    artist: str = Query(default=""),
    limit: int = Query(default=20, ge=1, le=MAX_CATALOG_LIMIT),
    offset: int = Query(default=0, ge=0, le=MAX_CATALOG_OFFSET),
    officialOnly: bool = Query(default=False),
):
    entity_type, clean_q, clean_artist = _validate_search_inputs(type, q, artist)
    try:
        items, has_more, source = mb.catalog_search(
            entity_type,
            q=clean_q,
            artist=clean_artist,
            limit=limit,
            offset=offset,
            official_only=officialOnly,
        )
    except mb.MusicBrainzError as error:
        raise _translate_mb_error(error) from error

    candidate_next_offset = offset + len(items)
    can_advance = bool(has_more and len(items) > 0 and candidate_next_offset <= MAX_CATALOG_OFFSET)
    next_offset = candidate_next_offset if can_advance else None

    return {
        "type": entity_type,
        "query": {"q": clean_q, "artist": clean_artist},
        "pagination": {
            "limit": limit,
            "offset": offset,
            "count": len(items),
            "hasMore": can_advance,
            "nextOffset": next_offset,
        },
        "source": source,
        "items": items,
    }


@router.get("/recordings/{mbid}/summary")
def recording_summary(mbid: str):
    canonical_mbid = _validate_mbid_param(mbid)
    try:
        return mb.catalog_recording_summary(canonical_mbid)
    except mb.MusicBrainzError as error:
        raise _translate_mb_error(error) from error


@router.get("/recordings/{mbid}")
def recording_detail(mbid: str):
    canonical_mbid = _validate_mbid_param(mbid)
    try:
        return mb.catalog_recording_detail(canonical_mbid)
    except mb.MusicBrainzError as error:
        raise _translate_mb_error(error) from error


@router.get("/artists/{mbid}/summary")
def artist_summary(mbid: str):
    canonical_mbid = _validate_mbid_param(mbid)
    try:
        return mb.catalog_artist_summary(canonical_mbid)
    except mb.MusicBrainzError as error:
        raise _translate_mb_error(error) from error


@router.get("/artists/{mbid}")
def artist_detail(mbid: str):
    canonical_mbid = _validate_mbid_param(mbid)
    try:
        return mb.catalog_artist_detail(canonical_mbid)
    except mb.MusicBrainzError as error:
        raise _translate_mb_error(error) from error


@router.get("/albums/{mbid}")
def album_detail(mbid: str):
    canonical_mbid = _validate_mbid_param(mbid)
    try:
        return mb.catalog_album_detail(canonical_mbid)
    except mb.MusicBrainzError as error:
        raise _translate_mb_error(error) from error


@router.get("/covers/{entity_type}/{mbid}")
def cover_target(entity_type: str, mbid: str):
    normalized_type = entity_type.strip().lower()
    if normalized_type not in COVER_ENTITY_TYPES:
        raise ServiceAPIError(
            400,
            "El tipo de portada debe ser 'recording', 'artist' o 'release-group'.",
            "INVALID_ENTITY_TYPE",
        )
    canonical_mbid = _validate_mbid_param(mbid)
    try:
        return mb.catalog_cover_target(normalized_type, canonical_mbid)
    except mb.MusicBrainzError as error:
        raise _translate_mb_error(error) from error
