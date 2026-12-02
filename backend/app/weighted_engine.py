"""Compose the existing recommendation engines with aggregate listening sessions."""

from collections.abc import Callable
from typing import TYPE_CHECKING

import psycopg

from . import musicbrainz as mb
from . import musicbrainz_db as catalog
from .auth import ServiceAPIError
from .config import read_env
from .content import explicit_metadata
from .graph import build_graph
from .weighted_recommendations import (
    VERSION,
    Channel,
    blend_ranked,
    configure_weights,
    dataset_hash,
)

if TYPE_CHECKING:
    from .main import RecommendationRequest


def _catalog_error(
    detail="No se pudo verificar el catálogo de la combinación ponderada.",
):
    return ServiceAPIError(503, detail, "WEIGHTED_CATALOG_UNAVAILABLE")


def _source(
    loader: Callable[["RecommendationRequest"], dict], body: "RecommendationRequest"
) -> tuple[Channel, set[str]]:
    try:
        data = loader(body)
    except (ServiceAPIError, mb.MusicBrainzError) as error:
        if error.status == 404:
            return Channel("empty"), set()
        if error.status >= 500:
            return Channel("unavailable"), set()
        raise
    pool = {item["song"]["id"]: item for item in data["recommendations"]}
    limited = {
        row["seedId"]
        for row in data["seedResults"]
        if row.get("searchLimited")
        or row["status"] in {"limit", "search_limit", "unavailable"}
    }
    return Channel(
        status="available" if pool else "empty",
        candidates=pool,
        model_version=data.get("modelVersion"),
        dataset_version=data.get("datasetVersion"),
    ), limited


def _listen_rows(
    seed_profiles: dict[str, tuple[dict, dict, str | None]],
) -> tuple[Channel, dict[str, dict[str, float]]]:
    from .listenbrainz import ALGORITHM, ListenBrainzError, similar_recordings

    canonical = list(
        dict.fromkeys(profile[0]["id"] for profile in seed_profiles.values())
    )
    try:
        rows = similar_recordings(canonical)
    except ListenBrainzError:
        return Channel("unavailable", model_version=ALGORITHM), {}
    return Channel(
        "empty",
        model_version=ALGORITHM,
        dataset_version=dataset_hash(rows, "listenbrainz"),
    ), rows


def _eligible(
    song: dict,
    artist: str | None,
    blocked_artists: set[str],
    blocked_versions: set[tuple[str, str]],
) -> bool:
    return bool(
        artist
        and artist not in blocked_artists
        and (artist, song["title"].strip().casefold()) not in blocked_versions
    )


def _listening_candidates(
    body: "RecommendationRequest",
    dsn: str,
    seed_profiles: dict[str, tuple[dict, dict, str | None]],
    rows: dict[str, dict[str, float]],
    identities: dict[str, str],
    blocked: set[str],
    blocked_artists: set[str],
    blocked_versions: set[tuple[str, str]],
    limit: int,
) -> tuple[dict[str, dict], set[str]]:
    per_recording: dict[str, dict[str, float]] = {}
    for seed, profile in seed_profiles.items():
        for raw_id, score in rows.get(profile[0]["id"], {}).items():
            candidate = identities[raw_id]
            if candidate in blocked:
                continue
            scores = per_recording.setdefault(candidate, {})
            scores[seed] = max(scores.get(seed, 0.0), score)

    ranked = sorted(
        per_recording, key=lambda mbid: (-max(per_recording[mbid].values()), mbid)
    )
    accepted = {}
    for mbid in ranked[:limit]:
        profile = catalog.recording_profile(dsn, mbid)
        if not profile:
            continue
        song, _, artist = profile
        if song["id"] != mbid or not _eligible(
            song, artist, blocked_artists, blocked_versions
        ):
            continue
        if not body.allow_explicit:
            content = catalog.recording_content_metadata(dsn, mbid)
            if (
                not content
                or explicit_metadata(content[0], content[1])
                or explicit_metadata(song.get("comment"))
            ):
                continue
        scores = per_recording[mbid]
        accepted[mbid] = {
            "song": song,
            "artistId": artist,
            "score": max(scores.values()),
            "reasons": [
                {"seedId": seed, "score": score} for seed, score in scores.items()
            ],
        }
    limited = {seed for mbid in ranked[limit:] for seed in per_recording[mbid]}
    return accepted, limited


def _verify_candidates(
    body: "RecommendationRequest",
    dsn: str,
    channels: dict[str, Channel],
    seeds: dict[str, tuple[dict, dict, str | None]],
    rows: dict[str, dict[str, float]],
    limit: int,
) -> set[str]:
    blocked_ids = {
        str(item)
        for item in body.seeds + body.exclude_recordings + body.rejected_recording_ids
    }
    artist_ids = {str(artist) for artist in body.exclude_artists}
    versions = {
        (str(item.artist_id), item.title.strip().casefold())
        for item in body.exclude_versions
    }
    requested_artists = artist_ids | {artist for artist, _ in versions}
    all_ids = blocked_ids | {
        mbid for channel in channels.values() for mbid in channel.candidates
    }
    all_ids.update(mbid for candidates in rows.values() for mbid in candidates)

    conn = catalog._connection(dsn)
    with conn.transaction():
        with conn.cursor() as cursor:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        identities = catalog.resolve_recording_ids(dsn, all_ids)
        artists = catalog.resolve_artist_ids(dsn, requested_artists)
        if set(identities) != all_ids or set(artists) != requested_artists:
            raise _catalog_error()
        if any(identities[seed] != profile[0]["id"] for seed, profile in seeds.items()):
            raise _catalog_error()
        blocked = blocked_ids | {identities[mbid] for mbid in blocked_ids}
        blocked_artists = artist_ids | {artists[artist] for artist in artist_ids}
        blocked_versions = versions | {
            (artists[artist], title) for artist, title in versions
        }

        for name in ("tags", "graph"):
            channel = channels[name]
            if channel.status == "available":
                channel.candidates = {
                    mbid: item
                    for mbid, item in channel.candidates.items()
                    if identities[mbid] == mbid
                    and mbid not in blocked
                    and _eligible(
                        item["song"],
                        item["artistId"],
                        blocked_artists,
                        blocked_versions,
                    )
                }
                if not channel.candidates:
                    channel.status = "empty"

        listens = channels["listens"]
        listens.candidates, limited = _listening_candidates(
            body,
            dsn,
            seeds,
            rows,
            identities,
            blocked,
            blocked_artists,
            blocked_versions,
            limit,
        )
        if listens.candidates:
            listens.status = "available"
        return limited


def _seed_results(seed_ids, profiles, ranked, selected, limited):
    covered = {seed for item in ranked for seed in item["seedIds"]}
    selected_ids: dict[str, list[str]] = {}
    for item in selected:
        for seed in item["seedIds"]:
            selected_ids.setdefault(seed, []).append(item["song"]["id"])

    details = []
    for seed in seed_ids:
        profile = profiles.get(seed)
        ids = selected_ids.get(seed, [])
        if profile is None:
            status, message = "not_found", "Esta canción no existe en el catálogo."
        elif ids:
            status, message = (
                "recommended",
                "Hay recomendaciones de la combinación ponderada.",
            )
        elif seed in covered:
            status, message = (
                "limit",
                "Hay conexiones elegibles fuera del cupo de esta tanda.",
            )
        elif seed in limited:
            status, message = (
                "search_limit",
                "Alguna señal quedó sin consultar o alcanzó su límite.",
            )
        else:
            status, message = (
                "no_candidates",
                "Las señales disponibles no encontraron canciones elegibles.",
            )
        details.append(
            {
                "seedId": seed,
                "title": profile[0]["title"] if profile else "Canción no disponible",
                "artist": profile[0]["artist"] if profile else "",
                "artistId": profile[2] if profile else None,
                "status": status,
                "message": message,
                "searchLimited": bool(profile and seed in limited),
                "recommendationIds": ids,
            }
        )
    return details


def recommend_weighted(
    body: "RecommendationRequest", recommend_tags, recommend_graph
) -> dict:
    if body.preferred_tags or body.discovery_mode != "balanced":
        raise ServiceAPIError(
            422,
            "La combinación ponderada requiere el modo equilibrado y no usa etiquetas preferidas.",
            "WEIGHTED_UNSUPPORTED_PREFERENCES",
        )
    try:
        weights = configure_weights(read_env("GRAPHU_WEIGHTED_WEIGHTS"))
    except (TypeError, ValueError) as error:
        raise ServiceAPIError(
            503,
            "La combinación ponderada tiene una configuración de pesos inválida.",
            "WEIGHTED_INVALID_CONFIGURATION",
        ) from error
    try:
        dsn = mb.pinned_local_dsn()
    except mb.MusicBrainzError as error:
        raise ServiceAPIError(
            503,
            "La combinación ponderada requiere MusicBrainz local para validar sus candidatos.",
            "WEIGHTED_LOCAL_CATALOG_REQUIRED",
        ) from error

    seed_ids = list(dict.fromkeys(str(seed) for seed in body.seeds))
    try:
        profiles = {
            seed: profile
            for seed in seed_ids
            if (profile := catalog.recording_profile(dsn, seed)) is not None
        }
        if not profiles:
            raise ServiceAPIError(
                404,
                "No se encontraron las semillas en el catálogo.",
                "RECOMMENDATION_SEEDS_NOT_FOUND",
            )
        limit = min(30, max(8, body.limit * 2))
        branch_body = body.model_copy(update={"limit": limit})
        channels = {}
        limited = set()
        for name, loader in (("tags", recommend_tags), ("graph", recommend_graph)):
            if weights[name] == 0:
                channels[name] = Channel("disabled")
            else:
                channels[name], capped = _source(loader, branch_body)
                limited.update(capped)
        if weights["listens"] == 0:
            channels["listens"], rows = Channel("disabled"), {}
        else:
            channels["listens"], rows = _listen_rows(profiles)
        limited.update(
            _verify_candidates(body, dsn, channels, profiles, rows, limit * 2)
        )
    except psycopg.Error as error:
        catalog.reset_connection()
        raise _catalog_error() from error

    if any(source.status == "unavailable" for source in channels.values()):
        if not any(source.status == "available" for source in channels.values()):
            raise ServiceAPIError(
                503,
                "No se pudo generar una tanda con las señales disponibles. Inténtalo de nuevo.",
                "WEIGHTED_SIGNALS_UNAVAILABLE",
            )
        limited.update(profiles)
    blend, dataset_version, ranked = blend_ranked(channels, weights, seed_ids)
    selected = ranked[: body.limit]
    seed_results = _seed_results(seed_ids, profiles, ranked, selected, limited)
    graph_seeds = [
        ({"id": row["seedId"], "title": row["title"], "artist": row["artist"]}, {})
        for row in seed_results
    ]
    return {
        "strategy": "weighted_hybrid",
        "modelVersion": VERSION,
        "datasetVersion": dataset_version,
        "blend": blend,
        "seedTags": list(
            dict.fromkeys(tag for item in selected for tag in item["sharedTags"])
        ),
        "recommendations": selected,
        "seedResults": seed_results,
        "graph": build_graph(graph_seeds, selected, seed_results),
    }
