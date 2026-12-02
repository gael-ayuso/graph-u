import hashlib
import json
import time
from collections import Counter
from collections.abc import Callable
from itertools import pairwise
from random import Random
from typing import Literal
from uuid import UUID

import networkx as nx
import psycopg
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StrictBool, field_validator

from . import musicbrainz as mb
from . import musicbrainz_db as mb_db
from . import musicbrainz_graph
from .auth import ServiceAPIError, internal_auth_status, verify_internal_auth
from .catalog_router import router as catalog_router
from .content import explicit_metadata
from .graph import build_graph
from .graph_expansion_router import router as graph_expansion_router
from .graph_recommendations import (
    GRAPH_CONFIG,
    GRAPH_VERSION,
    bounded_graph,
    rank_graph,
)
from .recommender import distribute, hybrid, interleave, rank
from .tag_recommendations import calculate as calculate_tags
from .tag_recommendations import choose_seed_vectors, project_seed
from .tag_recommendations import explain as explain_tags
from .tag_recommendations import get_model as get_tag_model
from .tag_recommendations import router as tag_router
from .weighted_engine import recommend_weighted

app = FastAPI(title="GraphU API", version="0.1.0")


@app.exception_handler(ServiceAPIError)
def handle_service_api_error(_request: Request, error: ServiceAPIError):
    return JSONResponse(
        status_code=error.status,
        content={"detail": error.detail, "code": error.code},
    )


@app.exception_handler(mb.MusicBrainzError)
def handle_musicbrainz_error(_request: Request, error: mb.MusicBrainzError):
    status = error.status if error.status in (400, 404, 503) else 503
    return JSONResponse(status_code=status,
                        content={"detail": "No se pudo consultar el catálogo musical.", "code": error.code})


app.include_router(catalog_router)
app.include_router(graph_expansion_router)
app.include_router(tag_router)

RECOMMENDATION_SECONDS = 45.0
# Margen del modo equilibrado: intercambia diferencias de afinidad de hasta 0.1.
EXPLORATION_JITTER = 0.05
# Margen de selección: no altera afinidades ni permite reordenar diferencias
# mayores que el doble del margen. Equilibrado conserva el comportamiento previo.
DISCOVERY_JITTER = {"conservative": 0.0, "balanced": EXPLORATION_JITTER, "adventurous": 0.15}
PREFERRED_TAG_BONUS = 0.15


@app.get("/health")
def health():
    return {
        "status": "ok",
        "musicbrainz": mb.active_source(),
        "internalAuth": internal_auth_status(),
    }


@app.get("/api/music/search", dependencies=[Depends(verify_internal_auth)])
def search(q: str = "", artist: str = ""):
    title, artist = q.strip(), artist.strip()
    if (not title and not artist) or any(0 < len(v) < 2 or len(v) > 150 for v in (title, artist)):
        raise HTTPException(400, "Escribe entre 2 y 150 caracteres en canción o artista.")
    try:
        return {"songs": mb.search(title, artist)}
    except mb.MusicBrainzError as error:
        raise HTTPException(error.status, str(error))


def _canonical_uuid(value: str) -> str:
    """Normalize UUIDs received from MusicBrainz as well as client input."""
    try:
        return str(UUID(value))
    except (ValueError, TypeError, AttributeError):
        return value


def _fresh(function, *args):
    """Bypass long-lived catalogue caches when persistent rejects require identity safety."""
    return getattr(function, "__wrapped__", function)(*args)


def _resolve_exclusions(seen: set[str], rejected: set[str]) -> tuple[set[str], bool, int]:
    """Resolve all IDs locally; in public fallback resolve persistent rejects only."""
    local = mb.active_source() == "local_db"
    before = mb.catalog_source_revision()
    # Choose the complete input independently of the source snapshot. The
    # resolver itself limits public fallback to persistent rejects.
    requested = seen | rejected
    resolved = (mb.resolve_recording_ids(requested) if requested == rejected else
                mb.resolve_recording_ids(requested, fallback_ids=rejected))
    if set(resolved) != requested:
        raise ValueError("incomplete recording identity mapping")
    local = mb.active_source() == "local_db"
    revision = mb.catalog_source_revision()
    if requested and revision != before:
        raise mb.MusicBrainzError("La fuente del catálogo cambió durante la verificación.", 503,
                                  "CATALOG_UNAVAILABLE")
    return {str(_validate_uuid(value)) for value in resolved.values()}, local, revision


def _check_exclusion_source(revision: int | None, code: str):
    if revision is not None:
        mb.active_source()
        if mb.catalog_source_revision() != revision:
            raise ServiceAPIError(503, "La fuente del catálogo cambió durante la verificación. Inténtalo de nuevo.", code)


def _validate_uuid(value):
    if not isinstance(value, str) or len(value) != 36:
        raise ValueError("Invalid UUID")
    try:
        parsed = UUID(value)
    except ValueError as error:
        raise ValueError("Invalid UUID") from error
    if str(parsed) != value.lower():
        raise ValueError("Invalid UUID")
    return parsed


class ExcludedVersion(BaseModel):
    artist_id: UUID = Field(alias="artistId")
    title: str

    @field_validator("artist_id", mode="before")
    @classmethod
    def validate_artist(cls, value):
        return _validate_uuid(value)

    @field_validator("title", mode="before")
    @classmethod
    def validate_title(cls, value):
        if not isinstance(value, str) or not value.strip():
            raise ValueError("Title must not be empty")
        return value


class RecommendationRequest(BaseModel):
    seeds: list[UUID] = Field(min_length=1, max_length=10)
    strategy: Literal["hybrid", "tfidf_cosine", "graph_pagerank", "weighted_hybrid"] = "hybrid"
    discovery_mode: Literal["conservative", "balanced", "adventurous"] = Field("balanced", alias="discoveryMode")
    allow_explicit: StrictBool = Field(True, alias="allowExplicit")
    preferred_tags: list[str] = Field(default_factory=list, max_length=30, alias="preferredTags")
    limit: int = Field(10, ge=1, le=30)
    exclude_artists: list[UUID] = Field(default_factory=list, max_length=200, alias="excludeArtists")
    exclude_recordings: list[UUID] = Field(default_factory=list, max_length=200, alias="excludeRecordings")
    rejected_recording_ids: list[UUID] = Field(default_factory=list, alias="rejectedRecordingIds")
    exclude_versions: list[ExcludedVersion] = Field(default_factory=list, max_length=200, alias="excludeVersions")

    @field_validator("seeds", "exclude_artists", "exclude_recordings", "rejected_recording_ids", mode="before")
    @classmethod
    def validate_ids(cls, value):
        if isinstance(value, list):
            return [_validate_uuid(item) for item in value]
        return value

    @field_validator("limit", mode="before")
    @classmethod
    def validate_limit(cls, value):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or (isinstance(value, float) and not value.is_integer()):
            raise ValueError("Limit must be an integer")
        return value

    @field_validator("preferred_tags", mode="before")
    @classmethod
    def validate_tags(cls, value):
        if not isinstance(value, list) or len(value) > 30:
            raise ValueError("Preferred tags must be a list of at most 30 tags")
        if any(not isinstance(tag, str) or not 1 <= len(tag.strip()) <= 40 for tag in value):
            raise ValueError("Each preferred tag must contain 1 to 40 characters")
        return list(dict.fromkeys(tag.strip().casefold() for tag in value))


def _eligible_tracks(artist_id: str, songs: list[dict], excluded_ids: set[str], excluded_versions: set[tuple[str, str]], *,
                     track_allowed: Callable[[dict], bool] | None = None, limit: int | None = None,
                     hint_source: bool = False) -> list[dict]:
    unique = {}
    artist_key = _canonical_uuid(artist_id)
    for song in songs:
        title = song["title"].strip().casefold()
        song_id = _canonical_uuid(song["id"])
        if song_id not in excluded_ids and (artist_key, title) not in excluded_versions and title not in unique:
            candidate = dict(song)
            if hint_source:
                candidate["_graphu_hint"] = True
            if track_allowed is not None and not track_allowed(candidate):
                continue
            unique[title] = {**candidate, "id": _canonical_uuid(candidate["id"])}
            if limit is not None and len(unique) >= limit:
                break
    return list(unique.values())


def _tracks(artist_id: str, hints: dict[str, list[tuple[float, dict]]], catalog: dict[str, list[dict] | None],
            allow_album: bool = True, excluded_ids: set[str] = frozenset(),
            excluded_versions: set[tuple[str, str]] = frozenset(), *, rng: Random,
            exploration_jitter: float = EXPLORATION_JITTER,
            track_allowed: Callable[[dict], bool] | None = None, fresh_catalog: bool = False) -> list[dict]:
    """Count only eligible, distinct hints before deciding whether to query albums."""
    songs = _eligible_tracks(artist_id, [song for _, song in sorted(hints.get(artist_id, []),
                             key=lambda h: -(h[0] + rng.uniform(-exploration_jitter, exploration_jitter)))],
                             excluded_ids, excluded_versions, track_allowed=track_allowed,
                             limit=2 if track_allowed is not None else None, hint_source=True)
    if len(songs) < 2 and allow_album:
        if artist_id not in catalog:
            catalog[artist_id] = mb._optional(lambda: _fresh(mb.album_tracks, artist_id) if fresh_catalog else mb.album_tracks(artist_id), None)
        # Copiar antes de mezclar: el catálogo puede venir de una caché compartida.
        album = list(catalog[artist_id] or [])
        rng.shuffle(album)
        songs += album
    return _eligible_tracks(artist_id, songs, excluded_ids, excluded_versions, track_allowed=track_allowed,
                            limit=2 if track_allowed is not None else None)


def _candidates(song: dict, tags: dict, artist_id: str | None, excluded: set[str], seed_ids: set[str], deadline: float, rng: Random,
                exploration_jitter: float = EXPLORATION_JITTER, preferred_tags: tuple[str, ...] = ()) -> dict:
    """Un perfil y cuatro señales independientes para esta canción."""
    top_tags = tuple(tag for tag, _ in Counter(tags).most_common(3))
    by_tags, source_failed, search_limited = [], False, False
    profiles = {}
    seed_profiles = {}
    queries = [(top_tags, True)] if top_tags else []
    if preferred_tags and not set(preferred_tags).issubset(top_tags):
        queries.append((preferred_tags, False))
    for query, seed_query in queries:
        if time.monotonic() >= deadline:
            search_limited = True
            break
        try:
            found_artists = (_fresh(mb.artists_by_tags, query) if mb.catalog_is_pinned() else
                             mb.artists_by_tags(query))
            for artist, artist_tags in found_artists:
                key = _canonical_uuid(artist["id"])
                profiles[key] = ({**artist, "id": key}, artist_tags)
                if seed_query:
                    seed_profiles[key] = profiles[key]
        except mb.PinnedCatalogError:
            raise
        except mb.MusicBrainzError:
            source_failed = True  # Las otras señales todavía pueden recomendar.
    # Preference profiles only affect selection priority. Keep the TF-IDF corpus
    # unchanged so unrelated preferred genres cannot change seed affinities.
    by_tags = rank([tags], list(seed_profiles.values()), exclude=excluded)
    signals = {"songs": {}, "listeners": {}, "collab": {}}
    hints = {}
    if time.monotonic() < deadline:
        similar_songs = mb.similar_songs(song)
    else:
        similar_songs, search_limited = (), True
    for similar, score, similar_artist in similar_songs:
        similar = {**similar, "id": _canonical_uuid(similar["id"])}
        similar_artist = _canonical_uuid(similar_artist)
        if similar["id"] in seed_ids or similar_artist in excluded or score <= 0:
            continue
        _, best, _ = signals["songs"].get(similar_artist, (None, 0.0, set()))
        signals["songs"][similar_artist] = ({"id": similar_artist, "name": similar["artist"]}, max(best, score), {song["id"]})
        hints.setdefault(similar_artist, []).append((score, similar))
    if artist_id:
        for name, source in (("listeners", lambda: mb.similar_artists(song["artist"])), ("collab", lambda: mb.collaborators(artist_id))):
            if time.monotonic() >= deadline:
                search_limited = True
                continue
            found = source()
            signals[name] = {_canonical_uuid(key): ({**artist, "id": _canonical_uuid(artist["id"])}, score, {song["id"]})
                             for key, (artist, score) in found.items()}
    artists = hybrid(by_tags, signals, exclude=excluded)
    # Variar la selección sin cambiar las puntuaciones ni sus explicaciones.
    preferred = set(preferred_tags)

    def priority(candidate):
        profile_tags = profiles.get(candidate[0]["id"], ({}, {}))[1]
        bonus = PREFERRED_TAG_BONUS if preferred.intersection(tag.casefold() for tag in profile_tags) else 0
        return -(candidate[1] + bonus + rng.uniform(-exploration_jitter, exploration_jitter))

    artists.sort(key=priority)
    return {"song": song, "artists": artists, "byId": {a[0]["id"]: a for a in artists}, "hints": hints,
            "sourceFailed": source_failed, "tracksFailed": False, "searchLimited": search_limited,
            "prepared": True, "exhausted": False, "yielded": False}


def _reason(branch: dict, song: dict, artist_id: str) -> dict | None:
    ranked = branch["byId"].get(artist_id)
    if ranked is None:
        return None
    _, score, shared, signals = ranked
    # Una pista de álbum no debe presentarse como similar directa en Last.fm.
    hinted = [track for _, track in branch["hints"].get(artist_id, [])]
    aliases = branch.get("hintCanonical", {})
    direct = any(track["id"] == song["id"] or aliases.get(track["id"]) == song["id"] for track in hinted)
    actual_signals = [name for name in signals if name != "songs" or direct]
    if "songs" in signals and not direct and any(track["title"].strip().casefold() == song["title"].strip().casefold() for track in hinted):
        actual_signals.append("versions")
    if not shared and not actual_signals:
        return None
    return {"seedId": branch["song"]["id"], "score": score, "sharedTags": shared, "signals": actual_signals}


def _seed_queue(branch: dict, catalog: dict, seed_ids: set[str], batch_size: int, catalog_limit: int, deadline: float, rng: Random,
                excluded_versions: set[tuple[str, str]] = frozenset(), exploration_jitter: float = EXPLORATION_JITTER,
                track_allowed: Callable[[dict], bool] | None = None, fresh_catalog: bool = False):
    artists = branch["artists"]
    queries = 0
    # Cargar solo los lotes que se consumen y seguir con otros artistas si faltan pistas.
    for start in range(0, len(artists), batch_size):
        batch = artists[start:start + batch_size]
        seconds = []
        for ranked in batch:
            artist, _, shared, signals = ranked
            # Las pistas de álbum solo tienen una razón propia si hay etiquetas u otra señal.
            allow_album = bool(shared or any(name != "songs" for name in signals))
            eligible_hints = _eligible_tracks(artist["id"], [song for _, song in branch["hints"].get(artist["id"], [])],
                                              seed_ids, excluded_versions, track_allowed=track_allowed,
                                              limit=2 if track_allowed is not None else None, hint_source=True)
            if allow_album and len(eligible_hints) < 2 and artist["id"] not in catalog:
                if queries >= catalog_limit or time.monotonic() >= deadline:
                    allow_album = False
                    branch["searchLimited"] = True
                else:
                    queries += 1
            tracks = [song for song in _tracks(artist["id"], branch["hints"], catalog, allow_album, seed_ids, excluded_versions,
                                              rng=rng, exploration_jitter=exploration_jitter, track_allowed=track_allowed,
                                              fresh_catalog=fresh_catalog)
                      if song["id"] not in seed_ids and _reason(branch, song, artist["id"]) is not None]
            for song in tracks:
                song.pop("_graphu_hint", None)
            if artist["id"] in catalog and catalog[artist["id"]] is None:
                branch["tracksFailed"] = True
            picks = interleave([ranked], {artist["id"]: tracks}, 2)
            for rec in picks:
                rec["reasons"] = [_reason(branch, rec["song"], rec["artistId"])]
            if picks:
                branch["yielded"] = True
                yield picks[0]
                seconds.extend(picks[1:])
        for rec in seconds:
            yield rec
    branch["exhausted"] = True


def _branch_queue(branch: dict, excluded: set[str], seed_ids: set[str], catalog: dict, batch_size: int, catalog_limit: int, deadline: float, rng: Random,
                  excluded_versions: set[tuple[str, str]] = frozenset(), excluded_ids: set[str] = frozenset(),
                  exploration_jitter: float = EXPLORATION_JITTER, preferred_tags: tuple[str, ...] = (),
                  allow_explicit: bool = True, content_checks: dict[str, tuple | None] | None = None,
                  resolve_candidates: bool = False, identity_cache: dict[str, str | None] | None = None,
                  fresh_catalog: bool = False, identity_attempts: set[str] | None = None):
    branch.update(_candidates(branch["song"], branch["tags"], branch["artistId"], excluded, seed_ids, deadline, rng,
                              exploration_jitter, preferred_tags))
    checks = content_checks if content_checks is not None else {}
    identities = identity_cache if identity_cache is not None else {}
    attempts = identity_attempts if identity_attempts is not None else set()
    # Last.fm no dice de qué disco es una canción: hay que comprobar que sea oficial (single/EP/álbum).
    # El catálogo de álbumes ya viene filtrado por la propia consulta.
    def track_allowed(song):
        song_id = _canonical_uuid(song["id"])
        original_id = song_id
        is_hint = song.get("_graphu_hint", False)
        # MusicBrainz album search already returns canonical recording IDs.
        # Last.fm hints may carry redirects and require separate verification.
        if resolve_candidates and is_hint:
            if song_id not in identities:
                if time.monotonic() >= deadline:
                    branch["searchLimited"] = True
                    return False
                if len(attempts) >= 4 and mb.active_source() != "local_db":
                    branch["searchLimited"] = True
                    return False
                attempts.add(song_id)
                try:
                    resolved = mb.resolve_recording_ids({song_id})
                    if set(resolved) != {song_id}:
                        raise ValueError("incomplete identity mapping")
                    identities[song_id] = str(_validate_uuid(resolved[song_id]))
                except mb.PinnedCatalogError:
                    raise
                except (mb.MusicBrainzError, ValueError, TypeError, AttributeError):
                    identities[song_id] = None
                    branch["searchLimited"] = True
                    return False
            song_id = identities[song_id]
            if song_id is None:
                branch["searchLimited"] = True
                return False
            if song_id in excluded_ids or song_id in seed_ids:
                return False
            branch.setdefault("hintCanonical", {})[original_id] = song_id
            identities.setdefault(song_id, song_id)
            song["id"] = song_id
        if allow_explicit and not is_hint:
            return True
        if not allow_explicit and explicit_metadata(song.get("comment")):
            return False
        if song_id not in checks:
            if time.monotonic() >= deadline:
                branch["searchLimited"] = True
                return False
            try:
                checks[song_id] = (_fresh(mb.recording_check, song_id) if mb.catalog_is_pinned() else
                                   mb.recording_check(song_id))
            except mb.PinnedCatalogError:
                raise
            except mb.MusicBrainzError as error:
                # 404: Last.fm a veces da MBID que ya no existen; no es un fallo temporal de la fuente.
                checks[song_id] = (False, False) if error.status == 404 else None
        if checks[song_id] is None:
            branch["tracksFailed"] = True
            return False
        explicit, official, *release = checks[song_id]
        allowed = (official or not is_hint) and (allow_explicit or not explicit)
        if allowed and release and not song.get("releaseMbid"):
            song.update(release[0])  # Last.fm no trae disco: la verificación ya dio uno oficial para la portada.
        return allowed

    yield from _seed_queue(branch, catalog, seed_ids | excluded_ids, batch_size, catalog_limit, deadline, rng,
                           excluded_versions, exploration_jitter, track_allowed, fresh_catalog)


def _recommend_tfidf(body: RecommendationRequest):
    # These hybrid-only controls would change cosine ranking; never silently ignore them.
    if body.preferred_tags or body.discovery_mode != "balanced":
        raise ServiceAPIError(422, "TF-IDF no admite etiquetas preferidas ni modos de exploración.",
                              "TFIDF_UNSUPPORTED_PREFERENCES")
    seed_ids = list(dict.fromkeys(str(seed) for seed in body.seeds))
    seen_recordings = {str(item) for item in body.exclude_recordings}
    rejected_recordings = {str(item) for item in body.rejected_recording_ids}
    excluded = seen_recordings | rejected_recordings
    if excluded:
        mb.active_source()
    request_revision = mb.catalog_source_revision() if excluded else None
    # Bounded enrichment prevents an unbounded catalogue walk. Signal truncation below.
    candidate_limit = min(90, max(30, body.limit * 3))
    tag_model = get_tag_model()
    weighted = body.strategy == "weighted_hybrid"
    excluded_artists = {str(item) for item in body.exclude_artists}
    excluded_versions = {(str(v.artist_id), v.title.strip().casefold()) for v in body.exclude_versions}
    if weighted:
        requested_artists = excluded_artists | {artist for artist, _ in excluded_versions}
        artists = mb_db.resolve_artist_ids(mb.pinned_local_dsn(), requested_artists)
        if set(artists) != requested_artists:
            raise ServiceAPIError(503, "No se pudieron verificar los artistas excluidos.",
                                  "TFIDF_CATALOG_UNAVAILABLE")
        excluded_artists |= {artists[artist] for artist in excluded_artists}
        excluded_versions |= {(artists[artist], title) for artist, title in excluded_versions}

    profiles = {}

    def profile(mbid, *, fresh=False):
        if mbid in profiles:
            return profiles[mbid]
        try:
            profiles[mbid] = (_fresh(mb.recording_profile, mbid) if weighted or rejected_recordings or fresh else
                              mb.recording_profile(mbid))
            return profiles[mbid]
        except mb.PinnedCatalogError:
            raise
        except mb.MusicBrainzError as exc:
            if exc.status == 404:
                return None
            raise ServiceAPIError(503, "No se pudo consultar el catálogo de grabaciones.",
                                  "TFIDF_CATALOG_UNAVAILABLE") from exc

    def canonical_recording(song):
        try:
            return str(_validate_uuid(song.get("id")))
        except (ValueError, TypeError, AttributeError) as exc:
            raise ServiceAPIError(503, "No se pudo verificar la identidad de una grabación.",
                                  "TFIDF_CATALOG_UNAVAILABLE") from exc

    seeds = []
    canonical_seeds = {}
    failed_seeds = {}
    blocked_recordings = set(excluded) | set(seed_ids)
    for seed_id in seed_ids:
        try:
            result = profile(seed_id, fresh=True)
        except ServiceAPIError:
            failed_seeds[seed_id] = "unavailable"
            seeds.append(({"id": seed_id, "title": "Canción no disponible", "artist": ""}, {}, None))
            continue
        if result is None:
            failed_seeds[seed_id] = "not_found"
            seeds.append(({"id": seed_id, "title": "Canción no disponible", "artist": ""}, {}, None))
            continue
        song, tags, artist_id = result
        canonical_seeds[seed_id] = canonical_recording(song)
        blocked_recordings.add(canonical_seeds[seed_id])
        seeds.append(({**song, "id": seed_id}, tags, _canonical_uuid(artist_id) if artist_id else None))

    if not canonical_seeds:
        if all(status == "not_found" for status in failed_seeds.values()):
            raise ServiceAPIError(404, "No se encontraron las semillas en el catálogo.",
                                  "RECOMMENDATION_SEEDS_NOT_FOUND")
        raise ServiceAPIError(503, "No se pudieron consultar las semillas en el catálogo.",
                              "TFIDF_SEED_UNAVAILABLE")
    seed_vectors = choose_seed_vectors(tag_model, canonical_seeds)
    tag_sources = {}
    if not weighted:
        seed_titles = {song["id"]: song["title"] for song, _, _ in seeds}
        for seed_id, canonical in canonical_seeds.items():
            if tag_model.has_vector(seed_vectors[seed_id]):
                tag_sources[seed_id] = {"type": "recording", "id": canonical, "name": seed_titles[seed_id]}
                continue
            try:
                sources = mb.recording_tag_sources(canonical)
            except mb.PinnedCatalogError:
                raise
            except mb.MusicBrainzError:
                failed_seeds[seed_id] = "unavailable"
                continue
            for source, tags in sources:
                vector = project_seed(tag_model, tags)
                if vector is not None:
                    seed_vectors[seed_id] = vector
                    tag_sources[seed_id] = source
                    break
                if source["type"] == "recording":
                    break
    ranking_seeds = [seed_id for seed_id in canonical_seeds if seed_id not in failed_seeds]
    if not ranking_seeds:
        raise ServiceAPIError(503, "No se pudieron consultar las etiquetas en el catálogo.",
                              "TFIDF_SEED_UNAVAILABLE")
    raw = calculate_tags(tag_model, ranking_seeds, candidate_limit + 1, blocked_recordings,
                         defer_explanations=True, seed_vectors=seed_vectors)
    resolved_before_ranking = False
    exclusion_revision = None
    if raw["recommendations"] and excluded and mb.active_source() == "local_db":
        try:
            resolved, local, revision = _resolve_exclusions(seen_recordings, rejected_recordings)
            if excluded:
                exclusion_revision = revision
            blocked_recordings.update(resolved)
            if local:
                # Exclude redirected recordings before the bounded ranking cut.
                raw = calculate_tags(tag_model, ranking_seeds, candidate_limit + 1,
                                     blocked_recordings,
                                     defer_explanations=True, seed_vectors=seed_vectors)
                resolved_before_ranking = True
        except mb.MusicBrainzError as exc:
            if exc.code == "TFIDF_LOCAL_CATALOG_REQUIRED":
                raise ServiceAPIError(503, "Resolver más de cuatro rechazos requiere un catálogo local disponible.",
                                      "TFIDF_LOCAL_CATALOG_REQUIRED") from exc
            raise ServiceAPIError(503, "No se pudieron resolver las exclusiones del catálogo.",
                                  "TFIDF_CATALOG_UNAVAILABLE") from exc
        except (ValueError, TypeError, AttributeError) as exc:
            raise ServiceAPIError(503, "No se pudieron resolver las exclusiones del catálogo.",
                                  "TFIDF_CATALOG_UNAVAILABLE") from exc

    recommendations = []
    emitted_ids = set()
    exclusions_resolved = not excluded or resolved_before_ranking
    for candidate in raw["recommendations"][:candidate_limit]:
        result = profile(candidate["recordingId"])
        if result is None:
            continue
        song, _, artist_id = result
        canonical_id = canonical_recording(song)
        if canonical_id in blocked_recordings or canonical_id in emitted_ids:
            continue
        try:
            artist_id = str(_validate_uuid(str(artist_id)))
        except (ValueError, TypeError, AttributeError) as exc:
            # A result without a valid artist breaks the downstream response contract.
            raise ServiceAPIError(503, "No se pudo verificar el artista de una grabación.",
                                  "TFIDF_CATALOG_UNAVAILABLE") from exc
        if artist_id in excluded_artists or (artist_id, song["title"].strip().casefold()) in excluded_versions:
            continue
        if not body.allow_explicit:
            try:
                explicit, *_ = (_fresh(mb.recording_check, canonical_id) if mb.catalog_is_pinned() else
                                mb.recording_check(canonical_id))
            except mb.MusicBrainzError as exc:
                raise ServiceAPIError(503, "No se pudo verificar el contenido de una grabación.",
                                      "TFIDF_CATALOG_UNAVAILABLE") from exc
            if explicit or explicit_metadata(song.get("comment")):
                continue
        # Resolve persistent rejects only when an otherwise eligible candidate exists.
        if not exclusions_resolved:
            try:
                resolved, _, revision = _resolve_exclusions(seen_recordings, rejected_recordings)
                if excluded:
                    exclusion_revision = revision
                blocked_recordings.update(resolved)
                exclusions_resolved = True
            except mb.MusicBrainzError as exc:
                if exc.code == "TFIDF_LOCAL_CATALOG_REQUIRED":
                    raise ServiceAPIError(503, "Resolver más de cuatro rechazos requiere un catálogo local disponible.",
                                          "TFIDF_LOCAL_CATALOG_REQUIRED") from exc
                raise ServiceAPIError(503, "No se pudieron resolver las exclusiones del catálogo.",
                                      "TFIDF_CATALOG_UNAVAILABLE") from exc
            except (ValueError, TypeError, AttributeError) as exc:
                raise ServiceAPIError(503, "No se pudieron resolver las exclusiones del catálogo.",
                                      "TFIDF_CATALOG_UNAVAILABLE") from exc
            if canonical_id in blocked_recordings:
                continue
        candidate = explain_tags(tag_model, ranking_seeds, candidate["recordingId"], seed_vectors=seed_vectors)
        reasons = []
        for reason in candidate["reasons"]:
            source = tag_sources.get(reason["seedId"])
            reasons.append({**reason, "signals": [], **({"tagSource": source} if source else {})})
        recommendations.append({"song": {**song, "id": canonical_id}, "artistId": artist_id,
                                "score": candidate["score"], "seedIds": candidate["seedIds"],
                                "sharedTags": candidate["sharedTags"], "signals": [], "reasons": reasons})
        emitted_ids.add(canonical_id)
        if len(recommendations) >= body.limit:
            break

    _check_exclusion_source(exclusion_revision, "TFIDF_CATALOG_UNAVAILABLE")
    _check_exclusion_source(request_revision, "TFIDF_CATALOG_UNAVAILABLE")
    raw_seed_results = {item["seedId"]: item for item in raw["seedResults"]}
    raw_seed_results.update({seed: {"status": status, "searchLimited": False}
                             for seed, status in failed_seeds.items()})
    seed_results = []
    for song, _, artist_id in seeds:
        ids = [rec["song"]["id"] for rec in recommendations if song["id"] in rec["seedIds"]]
        original = raw_seed_results[song["id"]]
        original_status = original["status"]
        branch_limited = original["searchLimited"]
        status = "recommended" if ids else original_status
        if not ids and branch_limited:
            status = "search_limit"
        elif status == "limit" and len(recommendations) < body.limit:
            status = "no_candidates"
        elif status == "recommended" and not ids:
            status = "limit" if len(recommendations) == body.limit else "no_candidates"
        message = ("Recomendaciones por etiquetas compartidas." if ids else
                   "Esta canción no existe en el catálogo." if status == "not_found" else
                   "No pudimos consultar esta canción. Inténtalo de nuevo." if status == "unavailable" else
                   "No se encontraron etiquetas aprovechables para esta canción." if status == "no_vector" else
                   "No hay recomendaciones elegibles entre los candidatos revisados.")
        source = tag_sources.get(song["id"])
        if source and source["type"] in ("album", "artist"):
            label = "álbum" if source["type"] == "album" else "artista"
            message = f"Etiquetas del {label} «{source['name']}». {message}"
        seed_results.append({"seedId": song["id"], "title": song["title"], "artist": song["artist"],
                             "artistId": artist_id, "status": status, "message": message,
                             "recommendationIds": ids, "searchLimited": branch_limited})
    seed_tags = list(dict.fromkeys(tag for rec in recommendations for tag in rec["sharedTags"]))
    return {"strategy": raw["strategy"], "modelVersion": raw["modelVersion"],
            "datasetVersion": raw["datasetVersion"], "seedTags": seed_tags,
            "recommendations": recommendations, "seedResults": seed_results,
            "graph": build_graph([(song, tags) for song, tags, _ in seeds], recommendations, seed_results)}


def _recommend_graph(body: RecommendationRequest):
    if body.preferred_tags or body.discovery_mode != "balanced":
        raise ServiceAPIError(422, "El grafo no admite etiquetas preferidas ni modos de exploración.",
                              "GRAPH_UNSUPPORTED_PREFERENCES")
    dsn = mb.pinned_local_dsn()
    seed_ids = list(dict.fromkeys(str(seed) for seed in body.seeds))
    excluded = {str(item) for item in body.exclude_recordings + body.rejected_recording_ids}
    excluded_artists = {str(item) for item in body.exclude_artists}
    excluded_versions = {(str(v.artist_id), v.title.strip().lower()) for v in body.exclude_versions}
    deadline = time.monotonic() + GRAPH_CONFIG["deadline_seconds"]
    diagnostic_io_failed = False

    def check_deadline():
        if time.monotonic() >= deadline:
            raise ServiceAPIError(503, "La consulta del grafo tardó demasiado. Inténtalo de nuevo.", "GRAPH_TIMEOUT")

    try:
        conn = mb_db._connection(dsn)
        with conn.transaction():
            with conn.cursor() as cursor:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            mappings = mb_db.resolve_recording_ids(dsn, set(seed_ids) | excluded)
            if set(mappings) != set(seed_ids) | excluded:
                raise ServiceAPIError(503, "No se pudieron verificar las exclusiones.", "GRAPH_CATALOG_UNAVAILABLE")
            blocked = excluded | set(seed_ids) | {mappings[item] for item in excluded | set(seed_ids)}
            artist_ids = excluded_artists | {artist for artist, _ in excluded_versions}
            if artist_ids:
                artist_mappings = mb_db.resolve_artist_ids(dsn, artist_ids)
                if set(artist_mappings) != artist_ids:
                    raise ServiceAPIError(503, "No se pudieron verificar las exclusiones.", "GRAPH_CATALOG_UNAVAILABLE")
                excluded_artists.update(artist_mappings[artist] for artist in excluded_artists.copy())
                excluded_versions.update(
                    (artist_mappings[artist], title) for artist, title in excluded_versions.copy()
                )
            seeds, canonical = [], {}
            for seed in seed_ids:
                check_deadline()
                try:
                    song, tags, artist_id = _fresh(mb.recording_profile, seed)
                    canonical[seed] = str(_validate_uuid(song["id"]))
                    if canonical[seed] != mappings[seed]:
                        raise ServiceAPIError(503, "No se pudo verificar la identidad de una semilla.", "GRAPH_CATALOG_UNAVAILABLE")
                    seeds.append(({**song, "id": seed}, tags, artist_id, "found"))
                except mb.MusicBrainzError as exc:
                    if exc.status != 404:
                        raise
                    seeds.append(({"id": seed, "title": "Canción no disponible", "artist": ""}, {}, None, "not_found"))
            if not canonical:
                raise ServiceAPIError(404, "No se encontraron las semillas en el catálogo.", "RECOMMENDATION_SEEDS_NOT_FOUND")
            labels = {f"recording:{canonical[song['id']]}": song["title"] for song, _, _, state in seeds if state == "found"}
            omitted = False

            def adjacent(node):
                nonlocal omitted
                check_deadline()
                rows, limited = musicbrainz_graph.neighbors(dsn, node)
                omitted |= limited
                for target, _, _, label in rows:
                    labels[target] = label
                return [(target, relation, weight) for target, relation, weight, _ in rows]

            roots = [f"recording:{value}" for value in canonical.values()]
            graph, limited = bounded_graph(roots, adjacent, max_depth=GRAPH_CONFIG["max_depth"],
                                           max_nodes=GRAPH_CONFIG["max_nodes"], max_edges=GRAPH_CONFIG["max_edges"])
            truncated = limited or omitted
            try:
                scores = rank_graph(graph, roots, alpha=GRAPH_CONFIG["alpha"], max_iter=GRAPH_CONFIG["max_iter"],
                                    tol=GRAPH_CONFIG["tol"])
            except nx.PowerIterationFailedConvergence as exc:
                raise ServiceAPIError(503, "No convergió el cálculo del grafo. Inténtalo de nuevo.",
                                      "GRAPH_DID_NOT_CONVERGE") from exc
            nodes = [{"id": node, "type": node.split(":", 1)[0], "mbid": node.split(":", 1)[1],
                      "label": labels.get(node, node)} for node in sorted(graph)]
            edges = [{"id": f"{relation}:{source}:{target}", "source": source, "target": target,
                      "type": relation, "weight": weight,
                      "provenance": "derived_reverse" if relation == "artist_recording" or relation.endswith("_reverse") else "observed"}
                     for source, target, data in sorted(graph.edges(data=True))
                     for relation, weight in sorted(data["relations"])]
            edges_by_pair = {}
            for edge in edges:
                edges_by_pair.setdefault((edge["source"], edge["target"]), edge)
            digest = hashlib.sha256(json.dumps({"nodes": nodes, "edges": edges}, ensure_ascii=False,
                                               sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            candidates = sorted((node for node in graph if node.startswith("recording:") and node[10:] not in blocked),
                                key=lambda node: (-scores[node], node))
            paths_by_seed = {
                seed: nx.single_source_shortest_path(graph, f"recording:{recording}")
                for seed, recording in canonical.items()
            }
            recommendations = []
            covered_seeds = set()
            overflow_seeds = set()
            diagnostic_limited = set()

            def mark_unchecked_seeds(index, pending):
                remaining = candidates[index:]
                diagnostic_limited.update(
                    seed for seed in pending
                    if any(candidate in paths_by_seed[seed] for candidate in remaining)
                )

            for index, node in enumerate(candidates):
                full = len(recommendations) == body.limit
                candidate_seeds = [seed for seed, paths in paths_by_seed.items() if node in paths]
                if full:
                    pending = paths_by_seed.keys() - covered_seeds - overflow_seeds
                    if not pending:
                        break
                    if pending.isdisjoint(candidate_seeds):
                        continue
                    if time.monotonic() >= deadline:
                        mark_unchecked_seeds(index, pending)
                        break
                else:
                    check_deadline()
                recording_id = node[10:]
                try:
                    try:
                        song, _, artist_id = _fresh(mb.recording_profile, recording_id)
                    except mb.MusicBrainzError as exc:
                        if exc.status == 404:
                            continue
                        raise
                    artist_id = str(_validate_uuid(str(artist_id)))
                    actual_id = str(_validate_uuid(song["id"]))
                    if actual_id != recording_id:
                        raise ServiceAPIError(503, "No se pudo verificar la identidad de una grabación.", "GRAPH_CATALOG_UNAVAILABLE")
                    if actual_id in blocked or artist_id in excluded_artists or (artist_id, song["title"].strip().lower()) in excluded_versions:
                        continue
                    if not body.allow_explicit:
                        explicit, *_ = _fresh(mb.recording_check, actual_id)
                        if explicit or explicit_metadata(song.get("comment")):
                            continue
                except (mb.PinnedCatalogError, psycopg.Error):
                    if full:
                        mark_unchecked_seeds(index, pending)
                        diagnostic_io_failed = True
                    # Let the read-only transaction roll back before using the verified results.
                    raise
                if full:
                    overflow_seeds.update(candidate_seeds)
                    continue
                check_deadline()
                reasons = [{
                    "seedId": seed,
                    "sharedTags": [],
                    "signals": [],
                    "connectionIds": [
                        edges_by_pair[(a, b)]["id"] for a, b in pairwise(paths_by_seed[seed][node])
                    ],
                } for seed in candidate_seeds]
                recommendations.append({"song": {**song, "id": actual_id}, "artistId": artist_id,
                                        "score": scores[node], "seedIds": candidate_seeds,
                                        "sharedTags": [], "signals": [], "reasons": reasons})
                covered_seeds.update(candidate_seeds)
            if len(recommendations) < body.limit:
                check_deadline()
    except (mb.PinnedCatalogError, psycopg.Error) as exc:
        mb_db.reset_connection()
        if not diagnostic_io_failed:
            raise ServiceAPIError(503, "No se pudo consultar el grafo musical.", "GRAPH_CATALOG_UNAVAILABLE") from exc
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        raise ServiceAPIError(503, "El catálogo devolvió datos de grafo inválidos.", "GRAPH_CATALOG_UNAVAILABLE") from exc

    seed_results = []
    for song, _, artist_id, state in seeds:
        ids = [item["song"]["id"] for item in recommendations if song["id"] in item["seedIds"]]
        search_limited = truncated or song["id"] in diagnostic_limited
        status = ("recommended" if ids else "not_found" if state == "not_found" else
                  "limit" if song["id"] in overflow_seeds else
                  "search_limit" if search_limited else "no_candidates")
        message = ("Conexiones observadas en MusicBrainz." if ids else
                   "Hay otras conexiones elegibles fuera del límite de resultados." if status == "limit" else
                   "La búsqueda de relaciones alcanzó sus límites." if status == "search_limit" else
                   "Esta canción no existe en el catálogo." if status == "not_found" else
                   "No se encontraron conexiones elegibles.")
        seed_results.append({"seedId": song["id"], "title": song["title"], "artist": song["artist"],
                             "artistId": artist_id, "status": status, "message": message,
                             "recommendationIds": ids, "searchLimited": search_limited})
    return {"strategy": "graph_pagerank", "modelVersion": GRAPH_VERSION,
            "datasetVersion": f"subgraph-sha256:{digest}", "seedTags": [],
            "recommendations": recommendations, "seedResults": seed_results,
            "graph": {"nodes": [], "edges": []},
            "relationGraph": {"version": GRAPH_VERSION, "nodes": nodes, "edges": edges,
                              "seedNodes": {seed: f"recording:{value}" for seed, value in canonical.items()},
                              "truncated": truncated, "limits": GRAPH_CONFIG}}


@app.post("/api/recommendations", dependencies=[Depends(verify_internal_auth)])
def recommend(body: RecommendationRequest):
    if body.rejected_recording_ids or body.strategy in {"graph_pagerank", "weighted_hybrid"}:
        with mb.pin_catalog():
            return _recommend_impl(body)
    return _recommend_impl(body)


def _recommend_impl(body: RecommendationRequest):
    if body.strategy == "weighted_hybrid":
        return recommend_weighted(body, _recommend_tfidf, _recommend_graph)
    if body.strategy == "graph_pagerank":
        return _recommend_graph(body)
    if body.strategy == "tfidf_cosine":
        return _recommend_tfidf(body)
    deadline = time.monotonic() + RECOMMENDATION_SECONDS
    rng = Random()  # Entropía nueva por petición, independiente de las canciones seed.
    if body.rejected_recording_ids or body.exclude_recordings:
        mb.active_source()
    request_revision = mb.catalog_source_revision() if body.rejected_recording_ids or body.exclude_recordings else None
    seeds, unavailable, missing_seeds, deferred = [], set(), set(), set()
    hybrid_seed_canonical = set()
    for seed_id in dict.fromkeys(body.seeds):
        if time.monotonic() >= deadline:
            deferred.add(str(seed_id))
            seeds.append(({"id": str(seed_id), "title": "Canción pendiente", "artist": ""}, {}, None))
            continue
        try:
            song, tags, artist = _fresh(mb.recording_profile, str(seed_id))
            hybrid_seed_canonical.add(_canonical_uuid(song["id"]))
            seeds.append(({**song, "id": str(seed_id)}, tags, _canonical_uuid(artist) if artist else None))
        except mb.PinnedCatalogError:
            raise
        except mb.MusicBrainzError as error:
            # Una semilla no disponible no bloquea las recomendaciones de las demás.
            unavailable.add(str(seed_id))
            if error.status == 404:
                missing_seeds.add(str(seed_id))
            seeds.append(({"id": str(seed_id), "title": "Canción no disponible", "artist": ""}, {}, None))
    excluded = {str(a) for a in body.exclude_artists}
    seed_ids = {_canonical_uuid(song["id"]) for song, _, _ in seeds} | hybrid_seed_canonical
    excluded_ids = seed_ids | {str(recording) for recording in body.exclude_recordings}
    excluded_ids.update(str(recording) for recording in body.rejected_recording_ids)
    seen_recordings = {str(recording) for recording in body.exclude_recordings}
    rejected_recordings = {str(recording) for recording in body.rejected_recording_ids}
    recording_exclusions = seen_recordings | rejected_recordings
    # Last.fm MBIDs may alias a seed even when the request has no exclusions.
    resolve_candidates = True
    exclusion_revision = None
    if recording_exclusions:
        try:
            resolved, local, revision = _resolve_exclusions(seen_recordings, rejected_recordings)
            if recording_exclusions:
                exclusion_revision = revision
            excluded_ids.update(resolved)
        except mb.MusicBrainzError as exc:
            if exc.code == "TFIDF_LOCAL_CATALOG_REQUIRED":
                raise ServiceAPIError(503, "Resolver más de cuatro rechazos requiere un catálogo local disponible.",
                                      "RECOMMENDATION_LOCAL_CATALOG_REQUIRED") from exc
            raise ServiceAPIError(503, "No se pudieron resolver las exclusiones del catálogo.",
                                  "RECOMMENDATION_CATALOG_UNAVAILABLE") from exc
        except (ValueError, TypeError, AttributeError) as exc:
            raise ServiceAPIError(503, "No se pudieron resolver las exclusiones del catálogo.",
                                  "RECOMMENDATION_CATALOG_UNAVAILABLE") from exc
    excluded_versions = {(str(version.artist_id), version.title.strip().casefold()) for version in body.exclude_versions}
    branches = [{"song": song, "tags": tags, "artistId": artist, "artists": [], "byId": {}, "hints": {},
                 "prepared": False, "searchLimited": False} for song, tags, artist in seeds
                if song["id"] not in unavailable | deferred]
    catalog = {}
    content_checks = {}
    candidate_identities = {}
    candidate_identity_attempts = set()
    batch_size = max(1, (body.limit + len(seeds) - 1) // len(seeds))
    # La API pública limita peticiones por segundo: no recorrer 100 catálogos vacíos
    # por semilla. La cuota separada evita que una semilla consuma la de las demás.
    catalog_limit = 100 if branches and mb.active_source() == "local_db" else max(1, 12 // len(seeds))
    recommendations = distribute([_branch_queue(branch, excluded, seed_ids, catalog, batch_size, catalog_limit, deadline, rng,
                                               excluded_versions, excluded_ids, DISCOVERY_JITTER[body.discovery_mode],
                                               tuple(body.preferred_tags), body.allow_explicit, content_checks,
                                               resolve_candidates, candidate_identities, True,
                                               candidate_identity_attempts)
                                  for branch in branches], body.limit)
    _check_exclusion_source(exclusion_revision, "RECOMMENDATION_CATALOG_UNAVAILABLE")
    _check_exclusion_source(request_revision, "RECOMMENDATION_CATALOG_UNAVAILABLE")
    for rec in recommendations:
        # También reconocer las semillas que comparten un resultado ya elegido, sin duplicarlo.
        rec["reasons"] = [reason for branch in branches if (reason := _reason(branch, rec["song"], rec["artistId"])) is not None]
        rec["seedIds"] = [reason["seedId"] for reason in rec["reasons"]]
        rec["sharedTags"] = list(dict.fromkeys(tag for reason in rec["reasons"] for tag in reason["sharedTags"]))
        rec["signals"] = list(dict.fromkeys(name for reason in rec["reasons"] for name in reason["signals"]))
        rec["score"] = max(reason["score"] for reason in rec["reasons"])
    by_seed = {branch["song"]["id"]: branch for branch in branches}
    seed_results = []
    for song, tags, artist_id in seeds:
        found = [rec["song"]["id"] for rec in recommendations if song["id"] in rec["seedIds"]]
        branch = by_seed.get(song["id"])
        if found:
            status = "recommended"
            message = "1 recomendación a partir de esta canción." if len(found) == 1 else f"{len(found)} recomendaciones a partir de esta canción."
        elif song["id"] in deferred or (branch is not None and branch["searchLimited"]):
            status, message = "search_limit", "La búsqueda alcanzó su límite de tiempo o consultas; quedaron candidatos sin revisar."
        elif song["id"] in missing_seeds:
            status, message = "not_found", "Esta canción no existe en el catálogo."
        elif branch is None:
            status, message = "unavailable", "No pudimos consultar todos los datos de esta canción. Inténtalo de nuevo."
        elif not branch["prepared"]:
            status, message = "limit", "No hubo espacio en esta tanda por el límite de resultados."
        elif not branch["artists"] and branch["sourceFailed"]:
            status, message = "unavailable", "No pudimos consultar todos los datos de esta canción. Inténtalo de nuevo."
        elif not branch["artists"]:
            status = "no_candidates"
            message = "No encontramos artistas nuevos con los datos disponibles de esta canción."
            if not tags:
                message += " No tiene etiquetas; tampoco obtuvimos similares ni colaboraciones utilizables."
            if body.exclude_artists:
                message += " Los artistas ya mostrados se excluyen; puedes empezar de nuevo."
        elif branch["exhausted"] and not branch["yielded"]:
            if branch["tracksFailed"]:
                status, message = "unavailable", "Encontramos artistas candidatos, pero falló la consulta de sus canciones. Inténtalo de nuevo."
            else:
                status, message = "no_tracks", "Encontramos artistas candidatos, pero no canciones nuevas utilizables en su catálogo."
        else:
            status, message = "limit", "No hubo espacio en esta tanda por el límite de resultados o de canciones por artista."
        seed_results.append({"seedId": song["id"], "title": song["title"], "artist": song["artist"],
                             "status": status, "message": message, "recommendationIds": found,
                             "artistId": _canonical_uuid(artist_id) if artist_id else None,
                             "searchLimited": song["id"] in deferred or bool(branch and branch["searchLimited"])})
    if seed_results and all(result["status"] in ("unavailable", "not_found") for result in seed_results):
        if all(result["status"] == "not_found" for result in seed_results):
            raise ServiceAPIError(404, "No se encontraron las semillas en el catálogo.",
                                  "RECOMMENDATION_SEEDS_NOT_FOUND")
        raise ServiceAPIError(503, "No se pudieron consultar las semillas en el catálogo.",
                              "RECOMMENDATION_CATALOG_UNAVAILABLE")
    # Solo descriptivas: estas etiquetas ya no restringen la búsqueda de otras semillas.
    seed_tags = list(dict.fromkeys(tag for _, tags, _ in seeds for tag, _ in Counter(tags).most_common(3)))
    graph = build_graph([(song, tags) for song, tags, _ in seeds], recommendations, seed_results)
    return {"seedTags": seed_tags, "recommendations": recommendations, "seedResults": seed_results, "graph": graph}
