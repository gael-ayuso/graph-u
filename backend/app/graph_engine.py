"""Orchestration engine for the MusicBrainz relationship PageRank strategy."""

from __future__ import annotations

import hashlib
import json
import time
from itertools import pairwise

import networkx as nx
import psycopg

from . import musicbrainz as mb
from . import musicbrainz_db as mb_db
from . import musicbrainz_graph
from . import recommendation_common as common
from .auth import ServiceAPIError
from .content import explicit_metadata
from .graph_recommendations import (
    GRAPH_CONFIG,
    GRAPH_VERSION,
    bounded_graph,
    rank_graph,
)
from .recommendation_common import RecommendationRequest


def recommend_graph(body: RecommendationRequest):
    if body.preferred_tags or body.discovery_mode != "balanced":
        raise ServiceAPIError(422, "El grafo no admite etiquetas preferidas ni modos de exploración.",
                              "GRAPH_UNSUPPORTED_PREFERENCES")
    dsn = mb.pinned_local_dsn()
    seed_ids = list(dict.fromkeys(str(seed) for seed in body.seeds))
    excluded = {str(item) for item in body.exclude_recordings + body.rejected_recording_ids}
    excluded_artists = {str(item) for item in body.exclude_artists}
    excluded_versions = common.excluded_version_set(body.exclude_versions)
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
            excluded_artists, excluded_versions = common.expand_local_artist_exclusions(
                dsn,
                excluded_artists,
                excluded_versions,
                error_detail="No se pudieron verificar las exclusiones.",
                error_code="GRAPH_CATALOG_UNAVAILABLE",
            )
            seeds, canonical = [], {}
            for seed in seed_ids:
                check_deadline()
                try:
                    song, tags, artist_id = common.fresh_call(mb.recording_profile, seed)
                    canonical[seed] = str(common.validate_uuid(song["id"]))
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
                        song, _, artist_id = common.fresh_call(mb.recording_profile, recording_id)
                    except mb.MusicBrainzError as exc:
                        if exc.status == 404:
                            continue
                        raise
                    artist_id = str(common.validate_uuid(str(artist_id)))
                    actual_id = str(common.validate_uuid(song["id"]))
                    if actual_id != recording_id:
                        raise ServiceAPIError(503, "No se pudo verificar la identidad de una grabación.", "GRAPH_CATALOG_UNAVAILABLE")
                    if actual_id in blocked or artist_id in excluded_artists or (artist_id, common.normalize_title(song["title"])) in excluded_versions:
                        continue
                    if not body.allow_explicit:
                        explicit, *_ = common.fresh_call(mb.recording_check, actual_id)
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
        seed_results.append(common.make_seed_result(
            seed_id=song["id"], title=song["title"], artist=song["artist"],
            artist_id=artist_id, status=status, message=message,
            recommendation_ids=ids, search_limited=search_limited,
        ))
    return {"strategy": "graph_pagerank", "modelVersion": GRAPH_VERSION,
            "datasetVersion": f"subgraph-sha256:{digest}", "seedTags": [],
            "recommendations": recommendations, "seedResults": seed_results,
            "graph": {"nodes": [], "edges": []},
            "relationGraph": {"version": GRAPH_VERSION, "nodes": nodes, "edges": edges,
                              "seedNodes": {seed: f"recording:{value}" for seed, value in canonical.items()},
                              "truncated": truncated, "limits": GRAPH_CONFIG}}
