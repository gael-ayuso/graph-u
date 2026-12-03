"""HTTP contract for the relationship strategy with a synthetic MusicBrainz catalog."""

from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import psycopg
import pytest
from conftest import song_dict, uid

from app import graph_engine
from app import musicbrainz as mb

pytestmark = pytest.mark.usefixtures("isolate_external_sources")

DSN = "postgresql://localhost/graph_fixture"
ROUTE = "/api/recommendations"
CATALOG_RECORDING_CHECK = mb.recording_check
SEED, CANDIDATE, SEED_ALIAS, SEEN, SEEN_ALIAS, REJECTED, REJECTED_ALIAS = map(
    uid, range(1, 8)
)
ARTIST = uid(20)
ARTIST_NODE = f"artist:{ARTIST}"
SEED_NODE = f"recording:{SEED}"
CANDIDATE_NODE = f"recording:{CANDIDATE}"


@pytest.fixture
def catalog(monkeypatch):
    monkeypatch.setenv("GRAPHU_INTERNAL_API_TOKEN", "")
    monkeypatch.setenv("GRAPHU_REQUIRE_INTERNAL_AUTH", "false")
    monkeypatch.setenv("MUSICBRAINZ_ALLOW_PUBLIC_FALLBACK", "true")
    monkeypatch.setenv("MUSICBRAINZ_DATABASE_URL", DSN)

    adjacency = {
        SEED_NODE: [(ARTIST_NODE, "credited_artist", 1.0, "Fixture Artist")],
        ARTIST_NODE: [(CANDIDATE_NODE, "artist_recording", 1.0, "Untagged")],
    }
    profiles = {
        SEED: (song_dict(SEED, "Seed", "Fixture Artist"), {"rock": 1}, ARTIST),
        CANDIDATE: (song_dict(CANDIDATE, "Untagged", "Fixture Artist"), {}, ARTIST),
    }
    redirects = {SEED_ALIAS: SEED, SEEN_ALIAS: SEEN, REJECTED_ALIAS: REJECTED}

    def local(read):
        def pinned_read(dsn, *args):
            assert dsn == DSN
            assert mb.active_source() == "local_db"
            return read(*args)

        return Mock(side_effect=pinned_read)

    connection = MagicMock()
    probe = Mock(return_value=True)
    open_connection = local(lambda: connection)
    resolve = local(lambda ids: {mbid: redirects.get(mbid, mbid) for mbid in ids})
    artist_redirects = {}
    resolve_artists = local(
        lambda ids: {mbid: artist_redirects.get(mbid, mbid) for mbid in ids}
    )
    profile = local(lambda mbid: profiles.get(redirects.get(mbid, mbid)))
    content = local(lambda _: (None, {}, True, {}))
    neighbors = local(lambda node: (adjacency.get(node, []), False))
    monkeypatch.setattr(mb.mb_db, "is_active", probe)
    monkeypatch.setattr(mb.mb_db, "_connection", open_connection)
    monkeypatch.setattr(mb.mb_db, "resolve_recording_ids", resolve)
    monkeypatch.setattr(mb.mb_db, "resolve_artist_ids", resolve_artists)
    monkeypatch.setattr(mb.mb_db, "recording_profile", profile)
    monkeypatch.setattr(mb.mb_db, "recording_content_metadata", content)
    monkeypatch.setattr(mb, "recording_check", CATALOG_RECORDING_CHECK)
    monkeypatch.setattr(graph_engine.musicbrainz_graph, "neighbors", neighbors)
    return SimpleNamespace(
        adjacency=adjacency,
        profiles=profiles,
        open_connection=open_connection,
        connection=connection,
        resolve=resolve,
        artist_redirects=artist_redirects,
        resolve_artists=resolve_artists,
        profile=profile,
        content=content,
        neighbors=neighbors,
    )


def post_graph(client, **payload):
    return client.post(
        ROUTE, json={"strategy": "graph_pagerank", "seeds": [SEED], **payload}
    )


def assert_graph_error(response, code):
    assert response.status_code == 503, response.text
    body = response.json()
    assert set(body) == {"code", "detail"}
    assert body["code"] == code


def test_graph_recommends_an_untagged_recording_with_traceable_connections(
    client, catalog
):
    original_neighbors = catalog.neighbors.side_effect

    def capped_neighbors(dsn, node):
        rows, _ = original_neighbors(dsn, node)
        return rows, node == ARTIST_NODE

    catalog.neighbors.side_effect = capped_neighbors
    response = post_graph(client, seeds=[SEED_ALIAS], allowExplicit=False)

    assert response.status_code == 200, response.text
    body = response.json()
    relation_graph = body["relationGraph"]
    assert body["strategy"] == "graph_pagerank"
    assert body["modelVersion"] == relation_graph["version"]
    assert body["datasetVersion"].startswith("subgraph-sha256:")
    assert relation_graph["seedNodes"] == {SEED_ALIAS: SEED_NODE}
    assert relation_graph["truncated"] is True
    assert body["seedResults"][0]["searchLimited"] is True
    assert body["seedResults"][0]["recommendationIds"] == [CANDIDATE]

    (recommendation,) = body["recommendations"]
    (reason,) = recommendation["reasons"]
    assert recommendation["song"]["id"] == CANDIDATE
    assert recommendation["score"] > 0
    assert reason["seedId"] == SEED_ALIAS
    assert reason["sharedTags"] == []
    by_id = {edge["id"]: edge for edge in relation_graph["edges"]}
    path = [by_id[edge_id] for edge_id in reason["connectionIds"]]
    assert [
        (edge["source"], edge["target"], edge["type"], edge["provenance"])
        for edge in path
    ] == [
        (SEED_NODE, ARTIST_NODE, "credited_artist", "observed"),
        (ARTIST_NODE, CANDIDATE_NODE, "artist_recording", "derived_reverse"),
    ]
    catalog.content.assert_called_once_with(DSN, CANDIDATE)


def test_graph_resolves_seen_and_rejected_aliases_before_applying_limit(
    client, catalog
):
    catalog.adjacency[ARTIST_NODE] += [
        (f"recording:{mbid}", "artist_recording", 2.0, title)
        for mbid, title in [(SEED, "Seed"), (SEEN, "Seen"), (REJECTED, "Rejected")]
    ]
    for mbid, title in [(SEEN, "Seen"), (REJECTED, "Rejected")]:
        catalog.profiles[mbid] = (song_dict(mbid, title, "Fixture Artist"), {}, ARTIST)
    response = post_graph(
        client,
        seeds=[SEED_ALIAS],
        excludeRecordings=[SEEN_ALIAS],
        rejectedRecordingIds=[REJECTED_ALIAS],
        limit=1,
    )

    assert response.status_code == 200, response.text
    assert [item["song"]["id"] for item in response.json()["recommendations"]] == [
        CANDIDATE
    ]
    catalog.resolve.assert_called_once_with(
        DSN, {SEED_ALIAS, SEEN_ALIAS, REJECTED_ALIAS}
    )


@pytest.mark.parametrize(
    "exclusions",
    [
        {"excludeArtists": [ARTIST]},
        {"excludeVersions": [{"artistId": ARTIST, "title": " UNTAGGED "}]},
    ],
)
def test_graph_excludes_the_requested_artist_or_recording_version(
    client, catalog, exclusions
):
    response = post_graph(client, **exclusions)

    assert response.status_code == 200, response.text
    assert response.json()["recommendations"] == []
    assert response.json()["seedResults"][0]["status"] == "no_candidates"


def test_graph_keeps_its_local_catalog_if_the_source_changes_during_expansion(
    client, catalog, monkeypatch
):
    original_neighbors = catalog.neighbors.side_effect

    def neighbors_during_switch(dsn, node):
        if node == SEED_NODE:
            monkeypatch.setenv("MUSICBRAINZ_DATABASE_URL", "")
        return original_neighbors(dsn, node)

    catalog.neighbors.side_effect = neighbors_during_switch
    response = post_graph(client, allowExplicit=False)

    assert response.status_code == 200, response.text
    assert [item["song"]["id"] for item in response.json()["recommendations"]] == [
        CANDIDATE
    ]
    assert {call.args[0] for call in catalog.neighbors.call_args_list} == {DSN}
    catalog.content.assert_called_once_with(DSN, CANDIDATE)
    assert_graph_error(post_graph(client), "GRAPH_LOCAL_CATALOG_REQUIRED")


def test_graph_requires_a_local_catalog(client, catalog, monkeypatch):
    monkeypatch.setenv("MUSICBRAINZ_DATABASE_URL", "")

    assert_graph_error(post_graph(client), "GRAPH_LOCAL_CATALOG_REQUIRED")
    catalog.open_connection.assert_not_called()
    catalog.neighbors.assert_not_called()


def test_graph_maps_real_nonconvergence_to_503(client, catalog, monkeypatch):
    monkeypatch.setitem(graph_engine.GRAPH_CONFIG, "max_iter", 1)

    assert_graph_error(post_graph(client), "GRAPH_DID_NOT_CONVERGE")
    catalog.profile.assert_called_once_with(DSN, SEED)


@pytest.mark.parametrize("read", ["open_connection", "neighbors", "profile"])
def test_graph_reports_local_catalog_failure_without_partial_results(
    client, catalog, read
):
    getattr(catalog, read).side_effect = psycopg.OperationalError("Fixture disconnect")

    assert_graph_error(post_graph(client), "GRAPH_CATALOG_UNAVAILABLE")


def test_graph_fails_if_an_exclusion_cannot_be_resolved(client, catalog):
    catalog.resolve.side_effect = lambda _dsn, _ids: {SEED: SEED}

    assert_graph_error(
        post_graph(client, rejectedRecordingIds=[REJECTED_ALIAS]),
        "GRAPH_CATALOG_UNAVAILABLE",
    )
    catalog.neighbors.assert_not_called()


def test_graph_marks_only_seeds_with_an_eligible_candidate_outside_the_limit(
    client, catalog
):
    other_seed, other_candidate, isolated_seed = map(uid, range(40, 43))
    other_artist = uid(43)
    other_artist_node = f"artist:{other_artist}"
    catalog.adjacency.update(
        {
            f"recording:{other_seed}": [
                (other_artist_node, "credited_artist", 1.0, "Other Artist")
            ],
            other_artist_node: [
                (
                    f"recording:{other_candidate}",
                    "artist_recording",
                    1.0,
                    "Other Candidate",
                )
            ],
        }
    )
    for mbid, title in [
        (other_seed, "Other Seed"),
        (other_candidate, "Other Candidate"),
        (isolated_seed, "Isolated Seed"),
    ]:
        catalog.profiles[mbid] = (
            song_dict(mbid, title, "Other Artist"),
            {},
            other_artist,
        )

    seeds = [SEED, other_seed, isolated_seed]
    full = post_graph(client, seeds=seeds, limit=2)
    capped = post_graph(client, seeds=seeds, limit=1)

    assert full.status_code == capped.status_code == 200
    first, second = full.json()["recommendations"]
    assert {first["song"]["id"], second["song"]["id"]} == {CANDIDATE, other_candidate}
    body = capped.json()
    assert [item["song"]["id"] for item in body["recommendations"]] == [
        first["song"]["id"]
    ]
    by_seed = {entry["seedId"]: entry for entry in body["seedResults"]}
    assert by_seed[first["seedIds"][0]]["status"] == "recommended"
    omitted = by_seed[second["seedIds"][0]]
    assert omitted["status"] == "limit"
    assert omitted["recommendationIds"] == []
    assert omitted["searchLimited"] is False
    assert by_seed[isolated_seed]["status"] == "no_candidates"


def test_graph_preserves_complete_batch_if_diagnostic_budget_expires(
    client, catalog, monkeypatch
):
    other_seed, other_candidate, isolated_seed, other_artist = map(uid, range(45, 49))
    other_artist_node = f"artist:{other_artist}"
    catalog.adjacency[f"recording:{other_seed}"] = [
        (other_artist_node, "credited_artist", 1.0, "Other Artist")
    ]
    catalog.adjacency[other_artist_node] = [
        (f"recording:{other_candidate}", "artist_recording", 1.0, "Other Candidate")
    ]
    for mbid in (other_seed, other_candidate, isolated_seed):
        catalog.profiles[mbid] = (
            song_dict(mbid, "Other Track", "Other Artist"),
            {},
            other_artist,
        )

    checks_after_candidate = 0

    def monotonic():
        nonlocal checks_after_candidate
        if any(
            call.args[1] in (CANDIDATE, other_candidate)
            for call in catalog.profile.call_args_list
        ):
            checks_after_candidate += 1
        return 100.0 if checks_after_candidate > 1 else 0.0

    monkeypatch.setattr(graph_engine, "time", SimpleNamespace(monotonic=monotonic))
    response = post_graph(client, seeds=[SEED, other_seed, isolated_seed], limit=1)

    assert response.status_code == 200, response.text
    body = response.json()
    assert len(body["recommendations"]) == 1
    statuses = {
        seed["seedId"]: (seed["status"], seed["searchLimited"])
        for seed in body["seedResults"]
    }
    assert {statuses[SEED], statuses[other_seed]} == {
        ("recommended", False),
        ("search_limit", True),
    }
    assert statuses[isolated_seed] == ("no_candidates", False)
    assert body["relationGraph"]["truncated"] is False


@pytest.mark.parametrize(
    ("failed_read", "error"),
    [("profile", psycopg.errors.QueryCanceled), ("content", psycopg.OperationalError)],
)
@pytest.mark.parametrize("limit", [1, 2])
def test_graph_rolls_back_failed_reads_and_preserves_only_complete_batches(
    client, catalog, failed_read, error, limit
):
    other_seed, other_candidate, other_artist = map(uid, range(52, 55))
    other_artist_node = f"artist:{other_artist}"
    catalog.adjacency[f"recording:{other_seed}"] = [
        (other_artist_node, "credited_artist", 1.0, "Other Artist")
    ]
    catalog.adjacency[other_artist_node] = [
        (f"recording:{other_candidate}", "artist_recording", 1.0, "Other Candidate")
    ]
    for mbid in (other_seed, other_candidate):
        catalog.profiles[mbid] = (
            song_dict(mbid, "Other Track", "Other Artist"),
            {},
            other_artist,
        )

    read = getattr(catalog, failed_read)
    original_read = read.side_effect
    visited = []

    def fail_second_candidate(dsn, mbid):
        if mbid in (CANDIDATE, other_candidate):
            visited.append(mbid)
            if len(visited) == 2:
                raise error("Fixture catalog query failed")
        return original_read(dsn, mbid)

    read.side_effect = fail_second_candidate
    response = post_graph(
        client, seeds=[SEED, other_seed], limit=limit, allowExplicit=False
    )

    assert len(visited) == 2
    transaction = catalog.connection.transaction.return_value
    assert transaction.__exit__.call_args.args[0] is mb.PinnedCatalogError
    if limit == 2:
        assert_graph_error(response, "GRAPH_CATALOG_UNAVAILABLE")
        return

    assert response.status_code == 200, response.text
    body = response.json()
    assert [item["song"]["id"] for item in body["recommendations"]] == [visited[0]]
    assert {
        (seed["status"], seed["searchLimited"]) for seed in body["seedResults"]
    } == {
        ("recommended", False),
        ("search_limit", True),
    }
    assert body["relationGraph"]["truncated"] is False


def test_graph_skips_diagnostic_reads_for_seeds_already_covered(client, catalog):
    extra, isolated_seed = uid(49), uid(50)
    catalog.profiles[extra] = (song_dict(extra, "Extra", "Fixture Artist"), {}, ARTIST)
    catalog.profiles[isolated_seed] = (
        song_dict(isolated_seed, "Isolated", "Fixture Artist"),
        {},
        ARTIST,
    )
    catalog.adjacency[ARTIST_NODE].append(
        (f"recording:{extra}", "artist_recording", 1.0, "Extra")
    )

    response = post_graph(client, seeds=[SEED, isolated_seed], limit=1)

    assert response.status_code == 200, response.text
    selected = response.json()["recommendations"][0]["song"]["id"]
    assert {call.args[1] for call in catalog.profile.call_args_list} == {
        SEED,
        isolated_seed,
        selected,
    }


@pytest.mark.parametrize("by_version", [False, True])
def test_graph_excludes_redirected_artist_ids_in_the_same_catalog(
    client, catalog, by_version
):
    alias = uid(51)
    catalog.artist_redirects[alias] = ARTIST
    excluded = (
        {"excludeVersions": [{"artistId": alias, "title": " Untagged "}]}
        if by_version
        else {"excludeArtists": [alias]}
    )

    response = post_graph(client, **excluded)

    assert response.status_code == 200, response.text
    assert response.json()["recommendations"] == []
    catalog.resolve_artists.assert_called_once_with(DSN, {alias})


def test_graph_skips_missing_recording_metadata_and_reports_a_missing_seed(
    client, catalog
):
    missing_candidate, missing_seed = uid(30), uid(31)
    catalog.adjacency[ARTIST_NODE].append(
        (f"recording:{missing_candidate}", "artist_recording", 2.0, "Missing recording")
    )

    response = post_graph(client, seeds=[SEED, missing_seed], limit=1)

    assert response.status_code == 200, response.text
    body = response.json()
    assert [item["song"]["id"] for item in body["recommendations"]] == [CANDIDATE]
    assert {seed["seedId"]: seed["status"] for seed in body["seedResults"]} == {
        SEED: "recommended",
        missing_seed: "not_found",
    }
