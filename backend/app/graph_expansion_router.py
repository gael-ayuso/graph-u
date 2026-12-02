"""Bounded, read-only adjacency for the interactive relation explorer."""
from fastapi import APIRouter, Depends, Query
import psycopg

from . import musicbrainz as mb, musicbrainz_db as db, musicbrainz_graph
from .auth import ServiceAPIError, verify_internal_auth
from .catalog_router import _validate_mbid_param
from .graph_recommendations import GRAPH_VERSION

router = APIRouter(prefix="/api/graph", tags=["graph"], dependencies=[Depends(verify_internal_auth)])
NEIGHBOR_LIMIT = 50


@router.get("/neighbors")
def graph_neighbors(type: str = Query(...), mbid: str = Query(...), version: str = Query(...)):
    if type not in ("recording", "artist"):
        raise ServiceAPIError(400, "El tipo de nodo no es válido.", "INVALID_ENTITY_TYPE")
    requested = _validate_mbid_param(mbid)
    if version != GRAPH_VERSION:
        raise ServiceAPIError(409, "La versión del grafo cambió. Inicia una exploración nueva.", "GRAPH_VERSION_MISMATCH")
    try:
        with mb.pin_catalog():
            dsn = mb.pinned_local_dsn()
            with db._connection(dsn).transaction():
                with db._connection(dsn).cursor() as cursor:
                    cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                summary = (db.recording_summary if type == "recording" else db.artist_summary)(dsn, requested)
                if not summary:
                    raise ServiceAPIError(404, "No se encontró el nodo en el catálogo.", "NOT_FOUND")
                canonical = str(summary["recordingMbid" if type == "recording" else "artistMbid"])
                source = f"{type}:{canonical}"
                rows, truncated = musicbrainz_graph.neighbors(dsn, source, limit=NEIGHBOR_LIMIT)
                nodes = [{"id": source, "type": type, "mbid": canonical,
                          "label": summary["title" if type == "recording" else "name"]}]
                edges = []
                seen = {source}
                for target, relation, weight, label in rows:
                    kind, target_mbid = target.split(":", 1)
                    if target not in seen:
                        nodes.append({"id": target, "type": kind, "mbid": target_mbid, "label": label})
                        seen.add(target)
                    edges.append({"id": f"{relation}:{source}:{target}", "source": source, "target": target,
                                  "type": relation, "weight": weight,
                                  "provenance": "derived_reverse" if relation == "artist_recording" or relation.endswith("_reverse") else "observed"})
                return {"version": GRAPH_VERSION, "node": source, "nodes": nodes, "edges": edges,
                        "truncated": truncated, "limit": NEIGHBOR_LIMIT}
    except mb.MusicBrainzError as error:
        raise ServiceAPIError(503, "El catálogo de relaciones no está disponible.", "GRAPH_CATALOG_UNAVAILABLE") from error
    except psycopg.Error as error:
        raise ServiceAPIError(503, "El catálogo de relaciones no está disponible.", "GRAPH_CATALOG_UNAVAILABLE") from error
