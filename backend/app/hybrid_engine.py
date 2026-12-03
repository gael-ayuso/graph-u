"""Orchestration engine for the multi-signal hybrid recommendation strategy."""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Callable
from random import Random

from . import musicbrainz as mb
from . import recommendation_common as common
from .auth import ServiceAPIError
from .content import explicit_metadata
from .graph import build_graph
from .recommendation_common import RecommendationRequest
from .recommender import distribute, hybrid, interleave, rank

RECOMMENDATION_SECONDS = 45.0
# Margen del modo equilibrado: intercambia diferencias de afinidad de hasta 0.1.
EXPLORATION_JITTER = 0.05
# Margen de selección: no altera afinidades ni permite reordenar diferencias
# mayores que el doble del margen. Equilibrado conserva el comportamiento previo.
DISCOVERY_JITTER = {"conservative": 0.0, "balanced": EXPLORATION_JITTER, "adventurous": 0.15}
PREFERRED_TAG_BONUS = 0.15


def _eligible_tracks(artist_id: str, songs: list[dict], excluded_ids: set[str], excluded_versions: set[tuple[str, str]], *,
                     track_allowed: Callable[[dict], bool] | None = None, limit: int | None = None,
                     hint_source: bool = False) -> list[dict]:
    unique = {}
    artist_key = common.canonical_uuid(artist_id)
    for song in songs:
        title = common.normalize_title(song["title"])
        song_id = common.canonical_uuid(song["id"])
        if song_id not in excluded_ids and (artist_key, title) not in excluded_versions and title not in unique:
            candidate = dict(song)
            if hint_source:
                candidate["_graphu_hint"] = True
            if track_allowed is not None and not track_allowed(candidate):
                continue
            unique[title] = {**candidate, "id": common.canonical_uuid(candidate["id"])}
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
            catalog[artist_id] = mb._optional(lambda: common.fresh_call(mb.album_tracks, artist_id) if fresh_catalog else mb.album_tracks(artist_id), None)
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
            found_artists = (common.fresh_call(mb.artists_by_tags, query) if mb.catalog_is_pinned() else
                             mb.artists_by_tags(query))
            for artist, artist_tags in found_artists:
                key = common.canonical_uuid(artist["id"])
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
        similar = {**similar, "id": common.canonical_uuid(similar["id"])}
        similar_artist = common.canonical_uuid(similar_artist)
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
            signals[name] = {common.canonical_uuid(key): ({**artist, "id": common.canonical_uuid(artist["id"])}, score, {song["id"]})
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
    if "songs" in signals and not direct and any(common.normalize_title(track["title"]) == common.normalize_title(song["title"]) for track in hinted):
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
        song_id = common.canonical_uuid(song["id"])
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
                    identities[song_id] = str(common.validate_uuid(resolved[song_id]))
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
                checks[song_id] = (common.fresh_call(mb.recording_check, song_id) if mb.catalog_is_pinned() else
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


def recommend_hybrid(body: RecommendationRequest):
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
            song, tags, artist = common.fresh_call(mb.recording_profile, str(seed_id))
            hybrid_seed_canonical.add(common.canonical_uuid(song["id"]))
            seeds.append(({**song, "id": str(seed_id)}, tags, common.canonical_uuid(artist) if artist else None))
        except mb.PinnedCatalogError:
            raise
        except mb.MusicBrainzError as error:
            # Una semilla no disponible no bloquea las recomendaciones de las demás.
            unavailable.add(str(seed_id))
            if error.status == 404:
                missing_seeds.add(str(seed_id))
            seeds.append(({"id": str(seed_id), "title": "Canción no disponible", "artist": ""}, {}, None))
    excluded = {str(a) for a in body.exclude_artists}
    seed_ids = {common.canonical_uuid(song["id"]) for song, _, _ in seeds} | hybrid_seed_canonical
    excluded_ids = seed_ids | {str(recording) for recording in body.exclude_recordings}
    excluded_ids.update(str(recording) for recording in body.rejected_recording_ids)
    seen_recordings = {str(recording) for recording in body.exclude_recordings}
    rejected_recordings = {str(recording) for recording in body.rejected_recording_ids}
    recording_exclusions = seen_recordings | rejected_recordings
    # Last.fm MBIDs may alias a seed even when the request has no exclusions.
    resolve_candidates = True
    exclusion_revision = None
    if recording_exclusions:
        resolved, _, revision = common.resolve_exclusions_or_raise(
            seen_recordings,
            rejected_recordings,
            local_required_code="RECOMMENDATION_LOCAL_CATALOG_REQUIRED",
            unavailable_code="RECOMMENDATION_CATALOG_UNAVAILABLE",
        )
        exclusion_revision = revision
        excluded_ids.update(resolved)
    excluded_versions = common.excluded_version_set(body.exclude_versions)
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
    common.check_exclusion_source(exclusion_revision, "RECOMMENDATION_CATALOG_UNAVAILABLE")
    common.check_exclusion_source(request_revision, "RECOMMENDATION_CATALOG_UNAVAILABLE")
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
        seed_results.append(common.make_seed_result(
            seed_id=song["id"], title=song["title"], artist=song["artist"],
            artist_id=common.canonical_uuid(artist_id) if artist_id else None,
            status=status, message=message, recommendation_ids=found,
            search_limited=song["id"] in deferred or bool(branch and branch["searchLimited"]),
        ))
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
