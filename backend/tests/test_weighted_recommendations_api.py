"""HTTP and engine integration tests for Stage 3 weighted hybrid recommendations."""

from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import psycopg
import pytest
from app.auth import ServiceAPIError
from app.tag_model import build_from_records
from app.weighted_recommendations import VERSION
from conftest import reachable_from, song_dict, uid

from app import graph_engine, listenbrainz, tag_recommendations, tfidf_engine
from app import musicbrainz as mb

pytestmark = pytest.mark.usefixtures("isolate_external_sources")

REAL_LOCAL_DB_ACTIVE = mb.is_local_db_active
REAL_RESOLVE_RECORDING_IDS = mb.resolve_recording_ids
REAL_RECORDING_CHECK = mb.recording_check

DSN = "postgresql://localhost/weighted_fixture"
ROUTE = "/api/recommendations"

SEED, SEED_ALIAS, MISSING_SEED = uid(1), uid(2), uid(3)
SEEN, SEEN_ALIAS, REJECTED, REJECTED_ALIAS = uid(4), uid(5), uid(6), uid(7)
CAND_A, CAND_B, CAND_C, CAND_D, CAND_ALIAS = uid(10), uid(11), uid(12), uid(13), uid(14)
ARTIST_1, ARTIST_2, ARTIST_3, ARTIST_ALIAS = uid(20), uid(21), uid(22), uid(23)


def _branch_response(
    strategy: str,
    recommendations: list[dict],
    seed_results: list[dict] | None = None,
    *,
    model_version: str = "model-v1",
    dataset_version: str = "dataset-v1",
) -> dict:
    return {
        "strategy": strategy,
        "modelVersion": model_version,
        "datasetVersion": dataset_version,
        "seedTags": [],
        "recommendations": recommendations,
        "seedResults": seed_results or [],
        "graph": {"nodes": [], "edges": []},
    }


def _rec(
    mbid: str,
    title: str,
    artist_id: str,
    artist_name: str,
    score: float,
    reasons: list[dict],
    *,
    comment: str | None = None,
) -> dict:
    song = song_dict(mbid, title, artist_name)
    if comment is not None:
        song["comment"] = comment
    return {
        "song": song,
        "artistId": artist_id,
        "score": score,
        "seedIds": [reason["seedId"] for reason in reasons],
        "sharedTags": list(
            dict.fromkeys(
                tag for reason in reasons for tag in reason.get("sharedTags", [])
            )
        ),
        "signals": list(
            dict.fromkeys(
                sig for reason in reasons for sig in reason.get("signals", [])
            )
        ),
        "reasons": reasons,
    }


@pytest.fixture
def weighted_env(monkeypatch):
    monkeypatch.setenv("GRAPHU_INTERNAL_API_TOKEN", "")
    monkeypatch.setenv("GRAPHU_REQUIRE_INTERNAL_AUTH", "false")
    monkeypatch.setenv("GRAPHU_WEIGHTED_WEIGHTS", "")
    monkeypatch.setenv("MUSICBRAINZ_ALLOW_PUBLIC_FALLBACK", "true")
    monkeypatch.setenv("MUSICBRAINZ_DATABASE_URL", DSN)

    profiles = {
        SEED: (
            song_dict(SEED, "Seed Track", "Artist 1"),
            {"rock": 2, "indie": 1},
            ARTIST_1,
        ),
        CAND_A: (song_dict(CAND_A, "Cand A", "Artist 1"), {"rock": 1}, ARTIST_1),
        CAND_B: (song_dict(CAND_B, "Cand B", "Artist 2"), {"indie": 1}, ARTIST_2),
        CAND_C: (song_dict(CAND_C, "Cand C", "Artist 3"), {"jazz": 1}, ARTIST_3),
        CAND_D: (song_dict(CAND_D, "Cand D", "Artist 2"), {"rock": 1}, ARTIST_2),
    }
    redirects = {
        SEED_ALIAS: SEED,
        SEEN_ALIAS: SEEN,
        REJECTED_ALIAS: REJECTED,
        CAND_ALIAS: CAND_C,
    }
    artist_redirects = {ARTIST_ALIAS: ARTIST_2}
    content_metadata = {}

    def local(read):
        def pinned_read(dsn, *args):
            assert dsn == DSN
            assert mb.active_source() == "local_db"
            return read(*args)

        return Mock(side_effect=pinned_read)

    connection = MagicMock()
    probe = Mock(return_value=True)
    open_connection = local(lambda: connection)
    reset_connection = Mock()
    resolve_recordings = local(
        lambda ids: {mbid: redirects.get(mbid, mbid) for mbid in ids}
    )
    resolve_artists = local(
        lambda ids: {mbid: artist_redirects.get(mbid, mbid) for mbid in ids}
    )
    recording_profile = local(lambda mbid: profiles.get(redirects.get(mbid, mbid)))
    recording_content = local(
        lambda mbid: content_metadata.get(mbid, (None, {}, True, {}))
    )

    monkeypatch.setattr(mb.mb_db, "is_active", probe)
    monkeypatch.setattr(mb.mb_db, "_connection", open_connection)
    monkeypatch.setattr(mb.mb_db, "reset_connection", reset_connection)
    monkeypatch.setattr(mb.mb_db, "resolve_recording_ids", resolve_recordings)
    monkeypatch.setattr(mb.mb_db, "resolve_artist_ids", resolve_artists)
    monkeypatch.setattr(mb.mb_db, "recording_profile", recording_profile)
    monkeypatch.setattr(mb.mb_db, "recording_content_metadata", recording_content)

    tags_loader = Mock(
        return_value=_branch_response(
            "tfidf_cosine", [], model_version="tfidf-v1", dataset_version="tags-ds"
        )
    )
    graph_loader = Mock(
        return_value=_branch_response(
            "graph_pagerank", [], model_version="graph-v1", dataset_version="graph-ds"
        )
    )
    listens_loader = Mock(return_value={})

    monkeypatch.setattr(tfidf_engine, "recommend_tfidf", tags_loader)
    monkeypatch.setattr(graph_engine, "recommend_graph", graph_loader)
    monkeypatch.setattr(listenbrainz, "similar_recordings", listens_loader)

    return SimpleNamespace(
        profiles=profiles,
        redirects=redirects,
        artist_redirects=artist_redirects,
        content_metadata=content_metadata,
        connection=connection,
        probe=probe,
        open_connection=open_connection,
        reset_connection=reset_connection,
        resolve_recordings=resolve_recordings,
        resolve_artists=resolve_artists,
        recording_profile=recording_profile,
        recording_content=recording_content,
        tags_loader=tags_loader,
        graph_loader=graph_loader,
        listens_loader=listens_loader,
    )


def post_weighted(client, **overrides):
    return client.post(
        ROUTE,
        json={"strategy": "weighted_hybrid", "seeds": [SEED], **overrides},
    )


def assert_error(response, status: int, code: str):
    assert response.status_code == status, response.text
    body = response.json()
    assert set(body) == {"code", "detail"}
    assert body["code"] == code


@pytest.mark.parametrize(
    "payload",
    [
        {"preferredTags": ["rock"]},
        {"discoveryMode": "conservative"},
        {"discoveryMode": "adventurous"},
    ],
)
def test_weighted_rejects_unsupported_preferences(client, weighted_env, payload):
    assert_error(
        post_weighted(client, **payload), 422, "WEIGHTED_UNSUPPORTED_PREFERENCES"
    )
    weighted_env.tags_loader.assert_not_called()
    weighted_env.graph_loader.assert_not_called()
    weighted_env.listens_loader.assert_not_called()


@pytest.mark.parametrize(
    "overrides",
    [
        {"seeds": []},
        {"seeds": ["not-a-uuid"]},
        {"limit": 0},
        {"limit": 31},
        {"limit": True},
        {"excludeRecordings": ["not-a-uuid"]},
        {"rejectedRecordingIds": ["not-a-uuid"]},
        {"excludeArtists": ["not-a-uuid"]},
        {"excludeVersions": [{"artistId": "not-a-uuid", "title": "Song"}]},
        {"excludeVersions": [{"artistId": ARTIST_1, "title": "   "}]},
        {"preferredTags": [""]},
    ],
)
def test_weighted_rejects_invalid_request_schema(client, weighted_env, overrides):
    assert post_weighted(client, **overrides).status_code == 422
    weighted_env.tags_loader.assert_not_called()
    weighted_env.graph_loader.assert_not_called()


def test_weighted_requires_internal_auth_when_configured(
    client, weighted_env, monkeypatch
):
    monkeypatch.setenv("GRAPHU_INTERNAL_API_TOKEN", "stage3-secret")
    assert_error(post_weighted(client), 401, "INVALID_INTERNAL_AUTH")


@pytest.mark.parametrize(
    "raw_weights",
    [
        "not-json",
        '{"tags": 0.5, "graph": 0.5}',
        '{"tags": 0.5, "graph": 0.5, "listens": 0.1}',
        '{"tags": -0.2, "graph": 0.7, "listens": 0.5}',
        '{"tags": true, "graph": 0.0, "listens": 0.0}',
    ],
)
def test_weighted_rejects_invalid_env_weights_with_503(
    client, weighted_env, monkeypatch, raw_weights
):
    monkeypatch.setenv("GRAPHU_WEIGHTED_WEIGHTS", raw_weights)
    assert_error(post_weighted(client), 503, "WEIGHTED_INVALID_CONFIGURATION")
    weighted_env.tags_loader.assert_not_called()


def test_weighted_requires_pinned_local_catalog(client, weighted_env, monkeypatch):
    monkeypatch.setenv("MUSICBRAINZ_DATABASE_URL", "")
    assert_error(post_weighted(client), 503, "WEIGHTED_LOCAL_CATALOG_REQUIRED")
    weighted_env.open_connection.assert_not_called()


def test_weighted_returns_404_when_all_seeds_are_missing(client, weighted_env):
    assert_error(
        post_weighted(client, seeds=[MISSING_SEED]),
        404,
        "RECOMMENDATION_SEEDS_NOT_FOUND",
    )
    weighted_env.tags_loader.assert_not_called()
    weighted_env.graph_loader.assert_not_called()
    weighted_env.listens_loader.assert_not_called()


def test_weighted_blends_three_signals_explains_graph_and_propagates_branch_limit(
    client, weighted_env, monkeypatch
):
    monkeypatch.setenv(
        "GRAPHU_WEIGHTED_WEIGHTS", '{"tags": 0.5, "graph": 0.3, "listens": 0.2}'
    )

    seen_limits = []

    def tags_loader(body):
        seen_limits.append(("tags", body.limit, body.allow_explicit))
        return _branch_response(
            "tfidf_cosine",
            [
                _rec(
                    CAND_A,
                    "Cand A",
                    ARTIST_1,
                    "Artist 1",
                    0.4,
                    [{"seedId": SEED, "sharedTags": ["rock"]}],
                ),
                _rec(
                    CAND_B,
                    "Cand B",
                    ARTIST_2,
                    "Artist 2",
                    0.8,
                    [{"seedId": SEED, "sharedTags": ["indie"]}],
                ),
            ],
            model_version="tfidf-v2",
            dataset_version="tags-ds-2",
        )

    def graph_loader(body):
        seen_limits.append(("graph", body.limit, body.allow_explicit))
        return _branch_response(
            "graph_pagerank",
            [
                _rec(CAND_A, "Cand A", ARTIST_1, "Artist 1", 0.05, [{"seedId": SEED}]),
                _rec(CAND_B, "Cand B", ARTIST_2, "Artist 2", 0.025, [{"seedId": SEED}]),
            ],
            model_version="graph-v2",
            dataset_version="graph-ds-2",
        )

    weighted_env.tags_loader.side_effect = tags_loader
    weighted_env.graph_loader.side_effect = graph_loader
    weighted_env.listens_loader.return_value = {
        SEED: {CAND_A: 50.0, CAND_C: 100.0},
    }

    response = post_weighted(client, seeds=[SEED], limit=5)

    assert response.status_code == 200, response.text
    assert seen_limits == [("tags", 10, True), ("graph", 10, True)]

    # Verify read-only REPEATABLE READ transaction was used for catalog verification
    cursor = weighted_env.connection.cursor.return_value.__enter__.return_value
    cursor.execute.assert_called_once_with(
        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
    )

    body = response.json()
    assert body["strategy"] == "weighted_hybrid"
    assert body["modelVersion"] == VERSION
    assert body["datasetVersion"].startswith("weighted-sha256:")
    assert body["blend"]["policy"] == "request_available_max_v1"
    assert body["blend"]["diversification"] == "artist_rounds_v1"
    assert body["blend"]["weights"] == {"tags": 0.5, "graph": 0.3, "listens": 0.2}
    assert body["blend"]["effectiveWeights"] == {
        "tags": 0.5,
        "graph": 0.3,
        "listens": 0.2,
    }
    assert body["blend"]["signals"]["tags"] == {
        "status": "available",
        "modelVersion": "tfidf-v2",
        "datasetVersion": "tags-ds-2",
    }
    assert body["blend"]["signals"]["graph"] == {
        "status": "available",
        "modelVersion": "graph-v2",
        "datasetVersion": "graph-ds-2",
    }
    assert body["blend"]["signals"]["listens"]["status"] == "available"
    assert body["blend"]["signals"]["listens"]["modelVersion"] == listenbrainz.ALGORITHM
    assert body["blend"]["signals"]["listens"]["datasetVersion"].startswith(
        "listenbrainz-sha256:"
    )

    # CAND_A: 0.5*(0.4/0.8) + 0.3*(0.05/0.05) + 0.2*(50/100) = 0.25 + 0.30 + 0.10 = 0.65
    # CAND_B: 0.5*(0.8/0.8) + 0.3*(0.025/0.05) + 0 = 0.50 + 0.15 = 0.65 (tie-break: uid 10 < uid 11 => CAND_A first)
    # CAND_C: 0.2*(100/100) = 0.20
    assert [item["song"]["id"] for item in body["recommendations"]] == [
        CAND_A,
        CAND_B,
        CAND_C,
    ]
    by_id = {item["song"]["id"]: item for item in body["recommendations"]}
    assert by_id[CAND_A]["score"] == pytest.approx(0.65)
    assert by_id[CAND_B]["score"] == pytest.approx(0.65)
    assert by_id[CAND_B]["signalScores"]["listens"] == {
        "rawScore": None,
        "normalizedScore": None,
        "contribution": 0.0,
    }
    assert by_id[CAND_C]["score"] == pytest.approx(0.20)
    assert by_id[CAND_C]["signals"] == ["listens"]
    assert body["seedTags"] == ["rock", "indie"]

    assert body["seedResults"] == [
        {
            "seedId": SEED,
            "title": "Seed Track",
            "artist": "Artist 1",
            "artistId": ARTIST_1,
            "status": "recommended",
            "message": "Hay recomendaciones de la combinación ponderada.",
            "searchLimited": False,
            "recommendationIds": [CAND_A, CAND_B, CAND_C],
        }
    ]
    reached = reachable_from(body["graph"], f"seed:{SEED}")
    assert {f"song:{CAND_A}", f"song:{CAND_B}", f"song:{CAND_C}"} <= reached


def test_weighted_per_seed_contribution_with_listens_100_and_0_and_two_tfidf_affinities(
    client, weighted_env, monkeypatch
):
    monkeypatch.setenv(
        "GRAPHU_WEIGHTED_WEIGHTS", '{"tags": 0.5, "graph": 0.0, "listens": 0.5}'
    )
    second_seed = uid(98)
    weighted_env.profiles[second_seed] = (
        song_dict(second_seed, "Second Seed", "Artist 2"),
        {"rock": 1},
        ARTIST_2,
    )

    weighted_env.tags_loader.return_value = _branch_response(
        "tfidf_cosine",
        [
            _rec(
                CAND_A,
                "Cand A",
                ARTIST_1,
                "Artist 1",
                0.8,
                [
                    {"seedId": SEED, "score": 0.8, "sharedTags": ["rock", "indie"]},
                    {"seedId": second_seed, "score": 0.2, "sharedTags": ["rock"]},
                ],
            )
        ],
    )
    weighted_env.listens_loader.return_value = {
        SEED: {CAND_A: 100.0},
        second_seed: {CAND_A: 0.0},
    }

    response = post_weighted(client, seeds=[SEED, second_seed], limit=2)
    assert response.status_code == 200, response.text
    [item] = response.json()["recommendations"]
    assert item["score"] == pytest.approx(1.0)
    reasons = {reason["seedId"]: reason for reason in item["reasons"]}
    assert reasons[SEED]["score"] == pytest.approx(
        0.5 * (0.8 / 0.8) + 0.5 * (100.0 / 100.0)
    )
    assert reasons[SEED]["signals"] == ["listens"]
    assert reasons[second_seed]["score"] == pytest.approx(0.5 * (0.2 / 0.8) + 0.0)


def test_weighted_skips_zero_weight_channels_and_renormalizes_active_weights(
    client, weighted_env, monkeypatch
):
    monkeypatch.setenv(
        "GRAPHU_WEIGHTED_WEIGHTS", '{"tags": 0, "graph": 0.6, "listens": 0.4}'
    )
    weighted_env.graph_loader.return_value = _branch_response(
        "graph_pagerank",
        [_rec(CAND_B, "Cand B", ARTIST_2, "Artist 2", 0.2, [{"seedId": SEED}])],
    )
    weighted_env.listens_loader.return_value = {}  # empty listens -> graph gets effective 1.0

    response = post_weighted(client)

    assert response.status_code == 200, response.text
    weighted_env.tags_loader.assert_not_called()
    body = response.json()
    assert body["blend"]["signals"]["tags"]["status"] == "disabled"
    assert body["blend"]["signals"]["graph"]["status"] == "available"
    assert body["blend"]["signals"]["listens"]["status"] == "empty"
    assert body["blend"]["effectiveWeights"] == {
        "tags": 0.0,
        "graph": pytest.approx(1.0),
        "listens": 0.0,
    }
    assert body["recommendations"][0]["score"] == pytest.approx(1.0)


def test_weighted_degrades_gracefully_when_one_source_is_unavailable_and_another_is_available(
    client, weighted_env, monkeypatch
):
    monkeypatch.setenv(
        "GRAPHU_WEIGHTED_WEIGHTS", '{"tags": 0.5, "graph": 0.3, "listens": 0.2}'
    )
    second_seed = uid(99)
    weighted_env.profiles[second_seed] = (
        song_dict(second_seed, "Second Seed", "Artist 3"),
        {},
        ARTIST_3,
    )
    weighted_env.tags_loader.return_value = _branch_response(
        "tfidf_cosine",
        [
            _rec(
                CAND_B,
                "Cand B",
                ARTIST_2,
                "Artist 2",
                0.8,
                [{"seedId": SEED, "sharedTags": ["indie"]}],
            )
        ],
    )
    weighted_env.graph_loader.side_effect = ServiceAPIError(
        503, "Graph unavailable", "GRAPH_CATALOG_UNAVAILABLE"
    )
    weighted_env.listens_loader.side_effect = listenbrainz.ListenBrainzError(
        "LB timeout"
    )

    response = post_weighted(client, seeds=[SEED, second_seed])

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["blend"]["signals"]["tags"]["status"] == "available"
    assert body["blend"]["signals"]["graph"]["status"] == "unavailable"
    assert body["blend"]["signals"]["listens"]["status"] == "unavailable"
    assert body["blend"]["effectiveWeights"] == {
        "tags": pytest.approx(1.0),
        "graph": 0.0,
        "listens": 0.0,
    }
    assert [item["song"]["id"] for item in body["recommendations"]] == [CAND_B]
    by_seed = {row["seedId"]: row for row in body["seedResults"]}
    assert by_seed[SEED]["status"] == "recommended"
    assert by_seed[SEED]["searchLimited"] is True
    assert by_seed[second_seed]["status"] == "search_limit"
    assert by_seed[second_seed]["searchLimited"] is True


def test_weighted_returns_200_no_candidates_when_all_sources_are_empty_vs_503_when_no_usable_sources_after_failure(
    client, weighted_env
):
    # Case 1: All sources succeed with empty results -> 200 no_candidates + not_found for missing seed
    empty_resp = post_weighted(client, seeds=[SEED, MISSING_SEED])
    assert empty_resp.status_code == 200, empty_resp.text
    empty_body = empty_resp.json()
    assert empty_body["recommendations"] == []
    assert [row["status"] for row in empty_body["seedResults"]] == [
        "no_candidates",
        "not_found",
    ]
    assert all(row["searchLimited"] is False for row in empty_body["seedResults"])

    # Case 2: At least one source fails (503 / ListenBrainzError) and others are empty (404 / []) -> 503
    weighted_env.tags_loader.side_effect = ServiceAPIError(404, "No seed", "NOT_FOUND")
    weighted_env.graph_loader.return_value = _branch_response("graph_pagerank", [])
    weighted_env.listens_loader.side_effect = listenbrainz.ListenBrainzError("LB down")

    failed_resp = post_weighted(client, seeds=[SEED])
    assert_error(failed_resp, 503, "WEIGHTED_SIGNALS_UNAVAILABLE")


def test_weighted_returns_503_when_usable_sources_become_empty_after_filtering_and_another_source_failed(
    client, weighted_env
):
    weighted_env.tags_loader.side_effect = mb.MusicBrainzError("Tags down", 503)
    weighted_env.graph_loader.return_value = _branch_response("graph_pagerank", [])
    # Listens returns only a rejected recording -> after filtering, listens becomes empty too
    weighted_env.listens_loader.return_value = {SEED: {REJECTED_ALIAS: 100.0}}

    response = post_weighted(client, rejectedRecordingIds=[REJECTED])
    assert_error(response, 503, "WEIGHTED_SIGNALS_UNAVAILABLE")


def test_weighted_propagates_non_5xx_branch_errors(client, weighted_env):
    weighted_env.tags_loader.side_effect = ServiceAPIError(
        422, "Bad branch input", "TFIDF_UNSUPPORTED_PREFERENCES"
    )
    assert_error(post_weighted(client), 422, "TFIDF_UNSUPPORTED_PREFERENCES")


@pytest.mark.parametrize(
    "failing_step", ["profile", "resolve_recordings", "resolve_artists"]
)
def test_weighted_maps_catalog_psycopg_errors_to_503_and_resets_connection(
    client, weighted_env, failing_step
):
    if failing_step == "profile":
        weighted_env.recording_profile.side_effect = psycopg.OperationalError(
            "Lost catalog"
        )
    elif failing_step == "resolve_recordings":
        weighted_env.resolve_recordings.side_effect = psycopg.OperationalError(
            "Lost resolver"
        )
    else:
        weighted_env.resolve_artists.side_effect = psycopg.OperationalError(
            "Lost artist resolver"
        )

    assert_error(
        post_weighted(client, excludeArtists=[ARTIST_1]),
        503,
        "WEIGHTED_CATALOG_UNAVAILABLE",
    )
    weighted_env.reset_connection.assert_called_once()


def test_weighted_fails_with_503_when_catalog_identity_verification_is_incomplete_or_mismatched(
    client, weighted_env
):
    weighted_env.resolve_recordings.side_effect = lambda _dsn, _ids: {}
    assert_error(post_weighted(client), 503, "WEIGHTED_CATALOG_UNAVAILABLE")

    weighted_env.resolve_recordings.side_effect = lambda _dsn, ids: {
        mbid: uid(999) for mbid in ids
    }
    assert_error(post_weighted(client), 503, "WEIGHTED_CATALOG_UNAVAILABLE")


def test_weighted_canonicalizes_seed_aliases_and_candidates_and_filters_persistent_rejects_before_scoring(
    client, weighted_env, monkeypatch
):
    monkeypatch.setenv(
        "GRAPHU_WEIGHTED_WEIGHTS", '{"tags": 0.4, "graph": 0.3, "listens": 0.3}'
    )
    # Seed is requested via SEED_ALIAS; canonical recording is SEED.
    # Tags returns a canonical candidate (CAND_A), an obsolete alias (CAND_ALIAS),
    # a rejected candidate (REJECTED), and an excluded version (excluded_ver_track).
    excluded_ver_track = uid(40)
    weighted_env.profiles[excluded_ver_track] = (
        song_dict(excluded_ver_track, "Excluded Version", "Artist 2"),
        {},
        ARTIST_2,
    )
    blocked_artist = uid(43)
    blocked_artist_alias = uid(42)
    excluded_artist_track = uid(41)
    weighted_env.profiles[excluded_artist_track] = (
        song_dict(excluded_artist_track, "Blocked Artist Track", "Artist 4"),
        {},
        blocked_artist,
    )
    weighted_env.artist_redirects[blocked_artist_alias] = blocked_artist

    weighted_env.tags_loader.return_value = _branch_response(
        "tfidf_cosine",
        [
            _rec(
                CAND_ALIAS,
                "Alias Should Drop",
                ARTIST_3,
                "Artist 3",
                1.0,
                [{"seedId": SEED_ALIAS, "sharedTags": ["rock"]}],
            ),
            _rec(
                REJECTED,
                "Rejected",
                ARTIST_1,
                "Artist 1",
                0.9,
                [{"seedId": SEED_ALIAS, "sharedTags": ["rock"]}],
            ),
            _rec(
                excluded_ver_track,
                "Excluded Version",
                ARTIST_2,
                "Artist 2",
                0.95,
                [{"seedId": SEED_ALIAS, "sharedTags": ["rock"]}],
            ),
            _rec(
                CAND_A,
                "Cand A",
                ARTIST_1,
                "Artist 1",
                0.5,
                [{"seedId": SEED_ALIAS, "sharedTags": ["rock"]}],
            ),
        ],
    )
    weighted_env.graph_loader.return_value = _branch_response(
        "graph_pagerank",
        [
            _rec(
                SEED,
                "Seed Canonical",
                ARTIST_1,
                "Artist 1",
                1.0,
                [{"seedId": SEED_ALIAS}],
            ),
            _rec(SEEN, "Seen", ARTIST_1, "Artist 1", 0.8, [{"seedId": SEED_ALIAS}]),
            _rec(
                excluded_artist_track,
                "Blocked Artist Track",
                blocked_artist,
                "Artist 4",
                0.7,
                [{"seedId": SEED_ALIAS}],
            ),
            _rec(
                CAND_B, "Cand B", ARTIST_2, "Artist 2", 0.25, [{"seedId": SEED_ALIAS}]
            ),
        ],
    )
    # ListenBrainz receives canonical SEED and returns:
    # - SEED_ALIAS (blocked seed alias!)
    # - REJECTED_ALIAS (blocked persistent reject via alias!)
    # - excluded_artist_track (blocked artist via redirected alias!)
    # - CAND_ALIAS (0.9) and CAND_C (0.4) -> both canonicalize to CAND_C BEFORE scoring with max 0.9!
    weighted_env.listens_loader.return_value = {
        SEED: {
            SEED_ALIAS: 999.0,
            REJECTED_ALIAS: 500.0,
            excluded_artist_track: 400.0,
            CAND_ALIAS: 0.9,
            CAND_C: 0.4,
        }
    }

    response = post_weighted(
        client,
        seeds=[SEED_ALIAS],
        excludeRecordings=[SEEN_ALIAS],
        rejectedRecordingIds=[REJECTED_ALIAS],
        excludeArtists=[blocked_artist_alias],
        excludeVersions=[{"artistId": ARTIST_ALIAS, "title": "  excluded version "}],
        limit=5,
    )

    assert response.status_code == 200, response.text
    # ListenBrainz must be queried with canonical seed MBID, never SEED_ALIAS
    weighted_env.listens_loader.assert_called_once_with([SEED])

    body = response.json()
    by_id = {item["song"]["id"]: item for item in body["recommendations"]}
    # Only CAND_A (tags), CAND_B (graph), CAND_C (listens) survive pre-scoring filtering!
    assert set(by_id) == {CAND_A, CAND_B, CAND_C}

    # Because blocked/alias high scores were removed BEFORE normalization,
    # each remaining channel normalizes against its true surviving maximum (0.5, 0.25, 0.9)!
    assert by_id[CAND_A]["signalScores"]["tags"]["normalizedScore"] == pytest.approx(
        1.0
    )
    assert by_id[CAND_A]["score"] == pytest.approx(0.4)
    assert by_id[CAND_B]["signalScores"]["graph"]["normalizedScore"] == pytest.approx(
        1.0
    )
    assert by_id[CAND_B]["score"] == pytest.approx(0.3)
    assert by_id[CAND_C]["signalScores"]["listens"]["rawScore"] == pytest.approx(0.9)
    assert by_id[CAND_C]["signalScores"]["listens"]["normalizedScore"] == pytest.approx(
        1.0
    )
    assert by_id[CAND_C]["score"] == pytest.approx(0.3)

    # Requested SEED_ALIAS is preserved in reasons, seedIds, seedResults, and graph
    assert all(item["seedIds"] == [SEED_ALIAS] for item in body["recommendations"])
    assert body["seedResults"][0]["seedId"] == SEED_ALIAS
    assert body["seedResults"][0]["status"] == "recommended"
    assert f"seed:{SEED_ALIAS}" in {node["id"] for node in body["graph"]["nodes"]}


def test_weighted_filters_explicit_listens_candidates_when_allow_explicit_is_false(
    client, weighted_env, monkeypatch
):
    monkeypatch.setenv(
        "GRAPHU_WEIGHTED_WEIGHTS", '{"tags": 0.0, "graph": 0.0, "listens": 1.0}'
    )
    exp_tag, exp_comment, missing_meta, clean_version = (
        uid(50),
        uid(51),
        uid(52),
        uid(53),
    )
    weighted_env.profiles.update(
        {
            exp_tag: (song_dict(exp_tag, "Explicit Tag", "Artist 1"), {}, ARTIST_1),
            exp_comment: (
                {
                    **song_dict(exp_comment, "Explicit Comment", "Artist 2"),
                    "comment": "explicit album edit",
                },
                {},
                ARTIST_2,
            ),
            missing_meta: (
                song_dict(missing_meta, "Missing Meta", "Artist 3"),
                {},
                ARTIST_3,
            ),
            clean_version: (
                {
                    **song_dict(clean_version, "Clean Edit", "Artist 3"),
                    "comment": "clean version of the explicit original",
                },
                {},
                ARTIST_3,
            ),
        }
    )
    weighted_env.content_metadata[exp_tag] = (None, {"explicit": 1}, True, {})
    weighted_env.content_metadata[exp_comment] = (None, {}, True, {})
    weighted_env.content_metadata[missing_meta] = None
    weighted_env.content_metadata[clean_version] = (
        "clean version of the explicit original",
        {},
        True,
        {},
    )
    weighted_env.content_metadata[CAND_A] = (None, {}, True, {})

    weighted_env.listens_loader.return_value = {
        SEED: {
            exp_tag: 100.0,
            exp_comment: 90.0,
            missing_meta: 80.0,
            clean_version: 50.0,
            CAND_A: 25.0,
        }
    }

    restricted = post_weighted(client, allowExplicit=False)
    assert restricted.status_code == 200, restricted.text
    restricted_recs = restricted.json()["recommendations"]
    assert [item["song"]["id"] for item in restricted_recs] == [clean_version, CAND_A]
    # Max normalization uses surviving clean_version (50.0), not filtered explicit (100.0)
    assert restricted_recs[0]["score"] == pytest.approx(1.0)
    assert restricted_recs[1]["score"] == pytest.approx(0.5)

    # allowExplicit=True keeps explicit candidates without consulting recording_content_metadata
    weighted_env.recording_content.reset_mock()
    allowed = post_weighted(client, allowExplicit=True)
    assert allowed.status_code == 200, allowed.text
    assert [item["song"]["id"] for item in allowed.json()["recommendations"]] == [
        exp_tag,
        exp_comment,
        missing_meta,
        clean_version,
        CAND_A,
    ]
    weighted_env.recording_content.assert_not_called()


def test_weighted_applies_artist_rounds_version_dedup_and_limit_seed_status_via_http(
    client, weighted_env, monkeypatch
):
    monkeypatch.setenv(
        "GRAPHU_WEIGHTED_WEIGHTS", '{"tags": 0.5, "graph": 0.5, "listens": 0.0}'
    )
    second_seed = uid(60)
    a1_second = uid(61)
    a2_dup_title = uid(62)
    weighted_env.profiles[second_seed] = (
        song_dict(second_seed, "Second Seed", "Artist 3"),
        {},
        ARTIST_3,
    )
    weighted_env.profiles[a1_second] = (
        song_dict(a1_second, "A1 Second", "Artist 1"),
        {},
        ARTIST_1,
    )
    weighted_env.profiles[a2_dup_title] = (
        song_dict(a2_dup_title, " cand b ", "Artist 2"),
        {},
        ARTIST_2,
    )

    weighted_env.tags_loader.return_value = _branch_response(
        "tfidf_cosine",
        [
            _rec(
                CAND_A,
                "Cand A",
                ARTIST_1,
                "Artist 1",
                1.0,
                [{"seedId": SEED, "sharedTags": ["rock"]}],
            ),
            _rec(
                a1_second,
                "A1 Second",
                ARTIST_1,
                "Artist 1",
                0.9,
                [{"seedId": SEED, "sharedTags": ["rock"]}],
            ),
            _rec(
                CAND_B,
                "Cand B",
                ARTIST_2,
                "Artist 2",
                0.6,
                [{"seedId": second_seed, "sharedTags": ["indie"]}],
            ),
        ],
    )
    weighted_env.graph_loader.return_value = _branch_response(
        "graph_pagerank",
        [
            _rec(CAND_A, "Cand A", ARTIST_1, "Artist 1", 1.0, [{"seedId": SEED}]),
            # Same artist + title as CAND_B but lower normalized score (0.5 * 0.1 = 0.05 < 0.30) -> deduplicated
            _rec(
                a2_dup_title,
                " cand b ",
                ARTIST_2,
                "Artist 2",
                0.1,
                [{"seedId": second_seed}],
            ),
        ],
    )

    # limit=1 selects CAND_A (Artist 1) in round 0 and leaves CAND_B (Artist 2, second_seed) outside limit
    capped = post_weighted(client, seeds=[SEED, second_seed], limit=1)
    assert capped.status_code == 200, capped.text
    capped_body = capped.json()
    assert [item["song"]["id"] for item in capped_body["recommendations"]] == [CAND_A]
    statuses = {
        row["seedId"]: (row["status"], row["searchLimited"])
        for row in capped_body["seedResults"]
    }
    assert statuses == {
        SEED: ("recommended", False),
        second_seed: ("limit", False),
    }

    # limit=3 orders Artist 1 (CAND_A), Artist 2 (CAND_B) in round 0, then Artist 1 (a1_second) in round 1
    full = post_weighted(client, seeds=[SEED, second_seed], limit=3)
    assert full.status_code == 200, full.text
    assert [item["song"]["id"] for item in full.json()["recommendations"]] == [
        CAND_A,
        CAND_B,
        a1_second,
    ]


def test_weighted_marks_listens_overflow_beyond_window_as_search_limit(
    client, weighted_env, monkeypatch
):
    monkeypatch.setenv(
        "GRAPHU_WEIGHTED_WEIGHTS", '{"tags": 0.0, "graph": 0.0, "listens": 1.0}'
    )
    second_seed = uid(70)
    weighted_env.profiles[second_seed] = (
        song_dict(second_seed, "Second Seed", "Artist 3"),
        {},
        ARTIST_3,
    )

    # With body.limit=1, branch limit = max(8, 2) = 8, listens window = limit * 2 = 16.
    # Add 16 higher-scoring candidates for SEED and 1 lower-scoring candidate for second_seed.
    rows_seed = {}
    for i in range(16):
        mbid = uid(200 + i)
        artist = uid(300 + i)
        weighted_env.profiles[mbid] = (
            song_dict(mbid, f"Track {i}", f"Artist {i}"),
            {},
            artist,
        )
        rows_seed[mbid] = 100.0 - i
    overflow_mbid = uid(299)
    weighted_env.profiles[overflow_mbid] = (
        song_dict(overflow_mbid, "Overflow", "Artist 99"),
        {},
        uid(399),
    )

    weighted_env.listens_loader.return_value = {
        SEED: rows_seed,
        second_seed: {overflow_mbid: 1.0},
    }

    response = post_weighted(client, seeds=[SEED, second_seed], limit=1)
    assert response.status_code == 200, response.text
    by_seed = {row["seedId"]: row for row in response.json()["seedResults"]}
    assert by_seed[SEED]["status"] == "recommended"
    assert by_seed[second_seed]["status"] == "search_limit"
    assert by_seed[second_seed]["searchLimited"] is True


@pytest.mark.parametrize("by_artist", [False, True])
def test_weighted_real_tfidf_excludes_alias_before_candidate_quota(
    client, tmp_path, monkeypatch, by_artist
):
    monkeypatch.setenv("GRAPHU_INTERNAL_API_TOKEN", "")
    monkeypatch.setenv("GRAPHU_REQUIRE_INTERNAL_AUTH", "false")
    monkeypatch.setenv(
        "GRAPHU_WEIGHTED_WEIGHTS", '{"tags": 1.0, "graph": 0.0, "listens": 0.0}'
    )
    monkeypatch.setenv("GRAPHU_TAG_MODEL_DIR", str(tmp_path))
    monkeypatch.setenv("MUSICBRAINZ_ALLOW_PUBLIC_FALLBACK", "true")
    monkeypatch.setenv("MUSICBRAINZ_DATABASE_URL", DSN)
    monkeypatch.setattr(tag_recommendations, "_models", {})

    candidates = [uid(1000 + i) for i in range(8 if by_artist else 30)]
    survivor = uid(1030)
    rejected_aliases = [uid(2000 + i) for i in range(8 if by_artist else 30)]
    records = [
        (SEED, ["rock"]),
        *((mbid, ["rock"]) for mbid in candidates),
        (survivor, ["rock"]),
    ]
    build_from_records(
        records, tmp_path, dataset_version="stage3-tfidf-alias-quota", shard_rows=8
    )

    profiles = {
        SEED: (song_dict(SEED, "Seed Track", "Artist 1"), {"rock": 1}, ARTIST_1),
        **{
            mbid: (song_dict(mbid, f"Cand {i}", "Artist 2"), {"rock": 1}, ARTIST_2)
            for i, mbid in enumerate(candidates)
        },
        survivor: (song_dict(survivor, "Survivor", "Artist 3"), {"rock": 1}, ARTIST_3),
    }
    redirects = dict(zip(rejected_aliases, candidates))
    artist_alias = uid(2031)

    connection = MagicMock()
    monkeypatch.setattr(mb, "is_local_db_active", REAL_LOCAL_DB_ACTIVE)
    monkeypatch.setattr(mb, "resolve_recording_ids", REAL_RESOLVE_RECORDING_IDS)
    monkeypatch.setattr(mb.mb_db, "is_active", lambda _dsn: True)
    monkeypatch.setattr(mb.mb_db, "_connection", lambda _dsn: connection)
    monkeypatch.setattr(
        mb.mb_db,
        "resolve_recording_ids",
        lambda _dsn, ids: {mbid: redirects.get(mbid, mbid) for mbid in ids},
    )
    monkeypatch.setattr(
        mb.mb_db,
        "resolve_artist_ids",
        lambda _dsn, ids: {
            mbid: ARTIST_2 if mbid == artist_alias else mbid for mbid in ids
        },
    )
    monkeypatch.setattr(
        mb.mb_db,
        "recording_profile",
        lambda _dsn, mbid: profiles.get(redirects.get(mbid, mbid)),
    )

    excluded = (
        {"excludeArtists": [artist_alias]}
        if by_artist
        else {"rejectedRecordingIds": rejected_aliases}
    )
    response = post_weighted(client, seeds=[SEED], limit=1, **excluded)
    assert response.status_code == 200, response.text
    body = response.json()
    assert [item["song"]["id"] for item in body["recommendations"]] == [survivor]
    assert body["seedResults"][0]["status"] == "recommended"


def test_weighted_real_tfidf_bypasses_warmed_profile_from_another_catalog(
    client, tmp_path, monkeypatch
):
    other_dsn = "postgresql://localhost/other_catalog_fixture"
    blocked_artist = uid(80)
    cand_reassigned = uid(1001)
    cand_explicit = uid(1002)
    cand_winner = uid(1003)

    build_from_records(
        [
            (SEED, ["rock"]),
            (cand_reassigned, ["rock"]),
            (cand_explicit, ["rock"]),
            (cand_winner, ["rock"]),
        ],
        tmp_path,
        dataset_version="stage3-tfidf-warmed-cache",
    )

    other_profiles = {
        SEED: (song_dict(SEED, "Old Seed", "Old Artist"), {"rock": 1}, ARTIST_1),
        cand_reassigned: (
            song_dict(cand_reassigned, "Reassigned", "Allowed In Other"),
            {"rock": 1},
            ARTIST_2,
        ),
        cand_explicit: (
            song_dict(cand_explicit, "Clean In Other", "Artist 2"),
            {"rock": 1},
            ARTIST_2,
        ),
        cand_winner: (
            song_dict(cand_winner, "Stale Winner", "Stale Artist"),
            {"rock": 1},
            ARTIST_2,
        ),
    }
    pinned_profiles = {
        SEED: (song_dict(SEED, "Pinned Seed", "Artist 1"), {"rock": 1}, ARTIST_1),
        cand_reassigned: (
            song_dict(cand_reassigned, "Reassigned", "Blocked Artist"),
            {"rock": 1},
            blocked_artist,
        ),
        cand_explicit: (
            song_dict(cand_explicit, "Explicit In Pinned", "Artist 2"),
            {"rock": 1},
            ARTIST_2,
        ),
        cand_winner: (
            song_dict(cand_winner, "Pinned Winner", "Pinned Artist"),
            {"rock": 1},
            ARTIST_3,
        ),
    }
    pinned_content = {
        cand_explicit: (None, {"explicit": 1}, True, {}),
        cand_winner: (None, {}, True, {}),
    }

    connection = MagicMock()
    monkeypatch.setenv("GRAPHU_INTERNAL_API_TOKEN", "")
    monkeypatch.setenv("GRAPHU_REQUIRE_INTERNAL_AUTH", "false")
    monkeypatch.setenv(
        "GRAPHU_WEIGHTED_WEIGHTS", '{"tags": 1.0, "graph": 0.0, "listens": 0.0}'
    )
    monkeypatch.setenv("GRAPHU_TAG_MODEL_DIR", str(tmp_path))
    monkeypatch.setenv("MUSICBRAINZ_ALLOW_PUBLIC_FALLBACK", "true")
    monkeypatch.setattr(tag_recommendations, "_models", {})

    monkeypatch.setattr(mb, "is_local_db_active", REAL_LOCAL_DB_ACTIVE)
    monkeypatch.setattr(mb, "resolve_recording_ids", REAL_RESOLVE_RECORDING_IDS)
    monkeypatch.setattr(mb, "recording_check", REAL_RECORDING_CHECK)
    monkeypatch.setattr(mb.mb_db, "is_active", lambda _dsn: True)
    monkeypatch.setattr(mb.mb_db, "_connection", lambda _dsn: connection)
    monkeypatch.setattr(
        mb.mb_db,
        "resolve_recording_ids",
        lambda _dsn, ids: {mbid: mbid for mbid in ids},
    )
    monkeypatch.setattr(
        mb.mb_db, "resolve_artist_ids", lambda _dsn, ids: {mbid: mbid for mbid in ids}
    )
    monkeypatch.setattr(
        mb.mb_db,
        "recording_profile",
        lambda dsn, mbid: (other_profiles if dsn == other_dsn else pinned_profiles).get(
            mbid
        ),
    )
    monkeypatch.setattr(
        mb.mb_db,
        "recording_content_metadata",
        lambda dsn, mbid: (
            (None, {}, True, {}) if dsn == other_dsn else pinned_content.get(mbid)
        ),
    )

    # Warm mb.recording_profile and mb.recording_check LRU caches from another catalog first
    monkeypatch.setenv("MUSICBRAINZ_DATABASE_URL", other_dsn)
    for mbid in (SEED, cand_reassigned, cand_explicit, cand_winner):
        assert mb.recording_profile(mbid)[2] != blocked_artist
    assert mb.recording_check(cand_explicit)[0] is False

    # Now switch to the pinned Stage 3 catalog and ensure stale warmed caches are ignored
    monkeypatch.setenv("MUSICBRAINZ_DATABASE_URL", DSN)
    mb.reset_source_cache()
    response = post_weighted(
        client,
        seeds=[SEED],
        limit=3,
        excludeArtists=[blocked_artist],
        allowExplicit=False,
    )
    assert response.status_code == 200, response.text
    recs = response.json()["recommendations"]
    assert [item["song"]["id"] for item in recs] == [cand_winner]
    assert recs[0]["song"]["title"] == "Pinned Winner"
    assert recs[0]["artistId"] == ARTIST_3
