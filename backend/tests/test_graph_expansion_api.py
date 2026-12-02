"""HTTP behavior of bounded relation expansion using an isolated catalog."""

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import psycopg
import pytest
from conftest import uid

from app import config, musicbrainz as mb
from app import graph_expansion_router as graph_router
from app.graph_recommendations import GRAPH_VERSION

pytestmark = pytest.mark.usefixtures("isolate_external_sources")

ROUTE = "/api/graph/neighbors"
DSN = "postgresql://localhost/graph_fixture"
REQUESTED, RECORDING, ARTIST, OTHER = map(uid, range(1, 5))


@pytest.fixture
def catalog(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "_ENV_FILE", tmp_path / ".env.local")
    monkeypatch.setenv("GRAPHU_INTERNAL_API_TOKEN", "")
    monkeypatch.setenv("GRAPHU_REQUIRE_INTERNAL_AUTH", "false")
    monkeypatch.setenv("MUSICBRAINZ_DATABASE_URL", DSN)
    monkeypatch.setattr(mb.mb_db, "is_active", lambda dsn: dsn == DSN)
    state = SimpleNamespace(in_transaction=False)

    @contextmanager
    def transaction():
        assert mb.pinned_local_dsn() == DSN
        state.in_transaction = True
        try:
            yield
        finally:
            state.in_transaction = False

    cursor = MagicMock()
    connection = MagicMock()
    connection.transaction.side_effect = transaction
    connection.cursor.return_value.__enter__.return_value = cursor

    def read_summary(dsn, requested):
        assert dsn == DSN and state.in_transaction and mb.catalog_is_pinned()
        assert requested == REQUESTED
        return {"recordingMbid": RECORDING, "title": "Recording"}

    def read_artist(dsn, requested):
        assert dsn == DSN and state.in_transaction and mb.catalog_is_pinned()
        assert requested == REQUESTED
        return {"artistMbid": ARTIST, "name": "Artist"}

    def read_neighbors(dsn, node, *, limit):
        assert dsn == DSN and state.in_transaction and mb.catalog_is_pinned()
        assert limit == 50
        if node == f"recording:{RECORDING}":
            return [(f"artist:{ARTIST}", "credited_artist", 1.0, "Artist")], False
        return [
            (f"recording:{RECORDING}", "artist_recording", 1.0, "Recording"),
            (f"artist:{OTHER}", "collaboration", 0.7, "Other"),
            (f"artist:{OTHER}", "member_of_band_reverse", 0.7, "Other"),
        ], True

    monkeypatch.setattr(graph_router.db, "_connection", Mock(return_value=connection))
    monkeypatch.setattr(graph_router.db, "recording_summary", Mock(side_effect=read_summary))
    monkeypatch.setattr(graph_router.db, "artist_summary", Mock(side_effect=read_artist))
    monkeypatch.setattr(graph_router.musicbrainz_graph, "neighbors", Mock(side_effect=read_neighbors))
    return SimpleNamespace(cursor=cursor, connection=connection)


def get_neighbors(client, **params):
    return client.get(ROUTE, params={"type": "recording", "mbid": REQUESTED,
                                     "version": GRAPH_VERSION, **params})


@pytest.mark.parametrize("kind", ["recording", "artist"])
def test_expansion_uses_canonical_id_and_preserves_typed_directed_edges(client, catalog, kind):
    response = get_neighbors(client, type=kind)
    assert response.status_code == 200, response.text
    body = response.json()
    source = f"{kind}:{RECORDING if kind == 'recording' else ARTIST}"
    assert body["version"] == GRAPH_VERSION
    assert body["node"] == source
    assert body["limit"] == 50
    assert body["truncated"] is (kind == "artist")
    assert body["nodes"][0] == {"id": source, "type": kind,
                                 "mbid": RECORDING if kind == "recording" else ARTIST,
                                 "label": "Recording" if kind == "recording" else "Artist"}
    assert len({node["id"] for node in body["nodes"]}) == len(body["nodes"])
    edge_data = [(e["target"], e["type"], e["weight"], e["provenance"]) for e in body["edges"]]
    if kind == "recording":
        assert edge_data == [(f"artist:{ARTIST}", "credited_artist", 1.0, "observed")]
    else:
        assert edge_data == [
            (f"recording:{RECORDING}", "artist_recording", 1.0, "derived_reverse"),
            (f"artist:{OTHER}", "collaboration", 0.7, "observed"),
            (f"artist:{OTHER}", "member_of_band_reverse", 0.7, "derived_reverse"),
        ]
    for edge in body["edges"]:
        assert edge["source"] == source
        assert edge["id"] == f'{edge["type"]}:{source}:{edge["target"]}'
        assert edge["target"] in {node["id"] for node in body["nodes"]}
    catalog.cursor.execute.assert_called_once_with(
        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
    )


def test_existing_isolated_node_has_empty_edges(client, catalog, monkeypatch):
    monkeypatch.setattr(graph_router.musicbrainz_graph, "neighbors", lambda *_args, **_kwargs: ([], False))
    response = get_neighbors(client)
    assert response.status_code == 200
    assert response.json()["edges"] == []
    assert len(response.json()["nodes"]) == 1
    assert response.json()["truncated"] is False


@pytest.mark.parametrize(("params", "status", "code"), [
    ({"type": "release"}, 400, "INVALID_ENTITY_TYPE"),
    ({"mbid": "not-a-uuid"}, 400, "INVALID_MBID"),
    ({"version": "different-version"}, 409, "GRAPH_VERSION_MISMATCH"),
])
def test_invalid_requests_fail_before_catalog_access(client, catalog, params, status, code):
    response = get_neighbors(client, **params)
    assert response.status_code == status
    assert response.json()["code"] == code
    catalog.connection.transaction.assert_not_called()
    graph_router.musicbrainz_graph.neighbors.assert_not_called()


def test_unknown_node_returns_not_found_without_expanding(client, catalog, monkeypatch):
    monkeypatch.setattr(graph_router.db, "recording_summary", lambda *_args: None)
    response = get_neighbors(client)
    assert response.status_code == 404
    assert response.json()["code"] == "NOT_FOUND"
    graph_router.musicbrainz_graph.neighbors.assert_not_called()


@pytest.mark.parametrize("failure", ["source", "read"])
def test_unavailable_catalog_does_not_return_partial_results(client, catalog, monkeypatch, failure):
    if failure == "source":
        monkeypatch.setattr(mb, "pinned_local_dsn", Mock(side_effect=mb.MusicBrainzError("unavailable")))
    else:
        graph_router.musicbrainz_graph.neighbors.side_effect = psycopg.OperationalError("unavailable")
    response = get_neighbors(client)
    assert response.status_code == 503
    assert response.json()["code"] == "GRAPH_CATALOG_UNAVAILABLE"
    assert "nodes" not in response.json()
