"""Orchestration engine for the recording-tag TF-IDF cosine strategy."""

from __future__ import annotations

from . import musicbrainz as mb
from . import recommendation_common as common
from .auth import ServiceAPIError
from .content import explicit_metadata
from .graph import build_graph
from .recommendation_common import RecommendationRequest
from .tag_recommendations import calculate as calculate_tags
from .tag_recommendations import choose_seed_vectors, project_seed
from .tag_recommendations import explain as explain_tags
from .tag_recommendations import get_model as get_tag_model


def recommend_tfidf(body: RecommendationRequest):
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
    excluded_versions = common.excluded_version_set(body.exclude_versions)
    if weighted:
        excluded_artists, excluded_versions = common.expand_local_artist_exclusions(
            mb.pinned_local_dsn(),
            excluded_artists,
            excluded_versions,
            error_detail="No se pudieron verificar los artistas excluidos.",
            error_code="TFIDF_CATALOG_UNAVAILABLE",
        )

    profiles = {}

    def profile(mbid, *, fresh=False):
        if mbid in profiles:
            return profiles[mbid]
        try:
            profiles[mbid] = (common.fresh_call(mb.recording_profile, mbid) if weighted or rejected_recordings or fresh else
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
            return str(common.validate_uuid(song.get("id")))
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
        seeds.append(({**song, "id": seed_id}, tags, common.canonical_uuid(artist_id) if artist_id else None))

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
        resolved, local, revision = common.resolve_exclusions_or_raise(
            seen_recordings,
            rejected_recordings,
            local_required_code="TFIDF_LOCAL_CATALOG_REQUIRED",
            unavailable_code="TFIDF_CATALOG_UNAVAILABLE",
        )
        if excluded:
            exclusion_revision = revision
        blocked_recordings.update(resolved)
        if local:
            # Exclude redirected recordings before the bounded ranking cut.
            raw = calculate_tags(tag_model, ranking_seeds, candidate_limit + 1,
                                 blocked_recordings,
                                 defer_explanations=True, seed_vectors=seed_vectors)
            resolved_before_ranking = True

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
            artist_id = str(common.validate_uuid(str(artist_id)))
        except (ValueError, TypeError, AttributeError) as exc:
            # A result without a valid artist breaks the downstream response contract.
            raise ServiceAPIError(503, "No se pudo verificar el artista de una grabación.",
                                  "TFIDF_CATALOG_UNAVAILABLE") from exc
        if artist_id in excluded_artists or (artist_id, common.normalize_title(song["title"])) in excluded_versions:
            continue
        if not body.allow_explicit:
            try:
                explicit, *_ = (common.fresh_call(mb.recording_check, canonical_id) if mb.catalog_is_pinned() else
                                mb.recording_check(canonical_id))
            except mb.MusicBrainzError as exc:
                raise ServiceAPIError(503, "No se pudo verificar el contenido de una grabación.",
                                      "TFIDF_CATALOG_UNAVAILABLE") from exc
            if explicit or explicit_metadata(song.get("comment")):
                continue
        # Resolve persistent rejects only when an otherwise eligible candidate exists.
        if not exclusions_resolved:
            resolved, _, revision = common.resolve_exclusions_or_raise(
                seen_recordings,
                rejected_recordings,
                local_required_code="TFIDF_LOCAL_CATALOG_REQUIRED",
                unavailable_code="TFIDF_CATALOG_UNAVAILABLE",
            )
            if excluded:
                exclusion_revision = revision
            blocked_recordings.update(resolved)
            exclusions_resolved = True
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

    common.check_exclusion_source(exclusion_revision, "TFIDF_CATALOG_UNAVAILABLE")
    common.check_exclusion_source(request_revision, "TFIDF_CATALOG_UNAVAILABLE")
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
        seed_results.append(common.make_seed_result(
            seed_id=song["id"], title=song["title"], artist=song["artist"],
            artist_id=artist_id, status=status, message=message,
            recommendation_ids=ids, search_limited=branch_limited,
        ))
    seed_tags = list(dict.fromkeys(tag for rec in recommendations for tag in rec["sharedTags"]))
    return {"strategy": raw["strategy"], "modelVersion": raw["modelVersion"],
            "datasetVersion": raw["datasetVersion"], "seedTags": seed_tags,
            "recommendations": recommendations, "seedResults": seed_results,
            "graph": build_graph([(song, tags) for song, tags, _ in seeds], recommendations, seed_results)}
