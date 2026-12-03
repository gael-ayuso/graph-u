"""HTTP integration tests for the recording-tag recommendation strategy."""

import json
import math
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import psycopg
import pytest
from conftest import artist_dict, reachable_from, song_dict, uid

from app import musicbrainz as mb
from app import recommendation_common, tag_recommendations
from app.tag_model import build_from_records, load_tag_model


pytestmark = pytest.mark.usefixtures("isolate_external_sources")

TAG_ROUTE = "/api/recommendations/tfidf"
RECOMMENDATIONS_ROUTE = "/api/recommendations"
DATASET = "fixture-v1"
CATALOG_GET = mb._get
CATALOG_ALBUM_TRACKS = mb.album_tracks
CATALOG_RECORDING_PROFILE = mb.recording_profile
CATALOG_RECORDING_CHECK = mb.recording_check
CATALOG_LOCAL_DB_ACTIVE = mb.is_local_db_active
CATALOG_RESOLVE_IDS = mb.resolve_recording_ids
ROCK_JAZZ_SEED, ROCK_SEED, EXCLUDED, JAZZ_MATCH, ISOLATED, UNTAGGED = map(uid, range(1, 7))
BEST, TIED, ROCK_MATCH = map(uid, range(10, 13))
UNKNOWN = uid(99)
RECORDS = [
    (TIED, ["jazz", "rock"]),
    (ISOLATED, ["ambient"]),
    (ROCK_SEED, ["rock"]),
    (EXCLUDED, ["rock", "jazz"]),
    (JAZZ_MATCH, ["jazz"]),
    (BEST, ["JAZZ", " rock "]),
    (UNTAGGED, []),
    (ROCK_MATCH, ["rock"]),
    (ROCK_JAZZ_SEED, ["rock", "jazz"]),
]


@pytest.fixture(autouse=True)
def local_settings(monkeypatch):
    monkeypatch.setenv("GRAPHU_INTERNAL_API_TOKEN", "")
    monkeypatch.setenv("GRAPHU_REQUIRE_INTERNAL_AUTH", "false")
    monkeypatch.setenv("GRAPHU_TAG_MODEL_DIR", "")
    monkeypatch.setenv("MUSICBRAINZ_DATABASE_URL", "")
    monkeypatch.setenv("MUSICBRAINZ_ALLOW_PUBLIC_FALLBACK", "true")
    monkeypatch.setattr(tag_recommendations, "_models", {})


@pytest.fixture
def model_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPHU_TAG_MODEL_DIR", str(tmp_path))
    return tmp_path


@pytest.fixture
def model_version(model_dir):
    return build_from_records(RECORDS, model_dir, dataset_version=DATASET, shard_rows=2)


@pytest.fixture
def catalog_profiles(monkeypatch):
    profiles = {
        mbid: (song_dict(mbid, f"Track {i}", f"Artist {i}"), dict.fromkeys(tags, 1), uid(100 + i))
        for i, (mbid, tags) in enumerate(RECORDS)
    }
    monkeypatch.setattr(mb, "recording_profile", profiles.__getitem__)
    monkeypatch.setattr(mb, "recording_check", lambda mbid: (mbid == TIED, True))
    monkeypatch.setattr(mb, "recording_tag_sources", lambda _mbid: [])
    return profiles


@pytest.fixture
def catalog(catalog_profiles, monkeypatch):
    def resolve_recording_ids(ids, **_):
        return {mbid: catalog_profiles[mbid][0]["id"] if mbid in catalog_profiles else mbid for mbid in ids}

    monkeypatch.setattr(mb, "resolve_recording_ids", resolve_recording_ids)
    return catalog_profiles


@pytest.fixture
def public_catalog(catalog_profiles, monkeypatch):
    monkeypatch.setattr(mb, "is_local_db_active", CATALOG_LOCAL_DB_ACTIVE)
    monkeypatch.setattr(mb, "resolve_recording_ids", CATALOG_RESOLVE_IDS)

    def get(path, **_params):
        mbid = path.removeprefix("/recording/")
        if mbid not in catalog_profiles:
            raise mb.MusicBrainzError("Recording not found", 404)
        return {"id": catalog_profiles[mbid][0]["id"]}

    lookup = Mock(side_effect=get)
    monkeypatch.setattr(mb, "_get", lookup)
    return lookup


@pytest.fixture
def concurrent_catalog_change(client):
    before_switch = Barrier(2, timeout=10)
    after_switch = Barrier(2, timeout=10)

    def pause_request():
        before_switch.wait()
        after_switch.wait()

    def post(payload, switch_catalog):
        with ThreadPoolExecutor(max_workers=1) as executor:
            response = executor.submit(client.post, RECOMMENDATIONS_ROUTE, json=payload)
            before_switch.wait()
            try:
                switch_catalog()
            finally:
                after_switch.wait()
            return response.result(timeout=10)

    return pause_request, post


@pytest.fixture
def routed_catalog(catalog_profiles, monkeypatch):
    songs = [catalog_profiles[mbid][0] for mbid in (EXCLUDED, BEST)]
    artist_id = catalog_profiles[BEST][2]
    monkeypatch.setattr(mb, "is_local_db_active", CATALOG_LOCAL_DB_ACTIVE)
    monkeypatch.setattr(mb, "resolve_recording_ids", CATALOG_RESOLVE_IDS)
    monkeypatch.setattr(mb, "recording_profile", CATALOG_RECORDING_PROFILE)
    monkeypatch.setattr(mb, "album_tracks", CATALOG_ALBUM_TRACKS)
    monkeypatch.setattr(mb.mb_db, "is_active", lambda _: True)
    monkeypatch.setattr(mb.mb_db, "resolve_recording_ids", lambda _dsn, ids: {mbid: mbid for mbid in ids})
    monkeypatch.setattr(mb.mb_db, "recording_profile", lambda _dsn, mbid: catalog_profiles[mbid])
    monkeypatch.setattr(mb.mb_db, "album_tracks", lambda _dsn, _artist_id: songs)
    monkeypatch.setattr(mb, "_recording_profile_api", catalog_profiles.__getitem__)
    monkeypatch.setattr(mb, "_album_tracks_api", lambda _: songs)
    monkeypatch.setattr(mb, "artists_by_tags", lambda _: [(artist_dict(artist_id, "Album artist"), {"rock": 1})])
    return catalog_profiles, songs


@pytest.fixture
def local_catalog_source(monkeypatch):
    monkeypatch.setenv("MUSICBRAINZ_DATABASE_URL", "postgresql://localhost/local_fixture")
    monkeypatch.setattr(mb, "is_local_db_active", CATALOG_LOCAL_DB_ACTIVE)
    monkeypatch.setattr(mb.mb_db, "is_active", lambda _: True)


def post_tfidf(client, route=TAG_ROUTE, **overrides):
    return client.post(
        route,
        json={"strategy": "tfidf_cosine", "seeds": [ROCK_JAZZ_SEED], "limit": 10, **overrides},
    )


def test_stable_cosine_ranking_with_ties_and_exclusions(client, model_version):
    request = {"excludeRecordings": [EXCLUDED, ROCK_SEED]}
    first = post_tfidf(client, **request)
    second = post_tfidf(client, **request)
    assert first.status_code == second.status_code == 200
    data = first.json()
    assert second.json() == data
    assert data["strategy"] == "tfidf_cosine"
    assert data["modelVersion"] == model_version
    assert data["datasetVersion"] == DATASET

    recommendations = data["recommendations"]
    assert [item["recordingId"] for item in recommendations] == [BEST, TIED, JAZZ_MATCH, ROCK_MATCH]
    # Eight nonempty recordings, with six containing rock and five containing jazz.
    rock_idf = math.log(9 / 7) + 1
    jazz_idf = math.log(9 / 6) + 1
    norm = math.hypot(rock_idf, jazz_idf)
    assert [item["score"] for item in recommendations] == pytest.approx(
        [1.0, 1.0, jazz_idf / norm, rock_idf / norm]
    )
    assert set(recommendations[0]["sharedTags"]) == {"jazz", "rock"}


def test_multiseed_limit_keeps_positive_reasons_from_each_seed(client, model_version):
    seeds = [ROCK_JAZZ_SEED, ROCK_SEED, UNTAGGED]
    response = post_tfidf(client, seeds=seeds, limit=1, excludeRecordings=[EXCLUDED])
    assert response.status_code == 200
    data = response.json()
    [winner] = data["recommendations"]
    assert winner["recordingId"] == BEST
    assert winner["seedIds"] == seeds[:2]
    reasons = {reason["seedId"]: reason for reason in winner["reasons"]}
    assert set(reasons) == set(seeds[:2])
    assert reasons[ROCK_JAZZ_SEED]["score"] == pytest.approx(1.0)
    # ROCK_SEED ranks ROCK_MATCH first, but still shares rock with the global winner.
    assert 0 < reasons[ROCK_SEED]["score"] < reasons[ROCK_JAZZ_SEED]["score"]
    assert reasons[ROCK_SEED]["sharedTags"] == ["rock"]
    assert winner["score"] == max(reason["score"] for reason in reasons.values())
    assert data["seedResults"] == [
        {"seedId": ROCK_JAZZ_SEED, "status": "recommended", "recommendationIds": [BEST]},
        {"seedId": ROCK_SEED, "status": "recommended", "recommendationIds": [BEST]},
        {"seedId": UNTAGGED, "status": "no_vector", "recommendationIds": []},
    ]


def test_multiseed_excludes_every_seed_and_omits_zero_score_reasons(client, model_version):
    response = post_tfidf(client, seeds=[ROCK_JAZZ_SEED, ROCK_SEED], excludeRecordings=[EXCLUDED])
    assert response.status_code == 200
    recommendations = {item["recordingId"]: item for item in response.json()["recommendations"]}
    assert set(recommendations) == {BEST, TIED, JAZZ_MATCH, ROCK_MATCH}
    assert recommendations[JAZZ_MATCH]["seedIds"] == [ROCK_JAZZ_SEED]
    assert [reason["seedId"] for reason in recommendations[JAZZ_MATCH]["reasons"]] == [ROCK_JAZZ_SEED]
    assert recommendations[ROCK_MATCH]["score"] == pytest.approx(1.0)


@pytest.mark.parametrize(
    ("seeds", "statuses"),
    [
        ([UNTAGGED, UNKNOWN], ["no_vector", "no_vector"]),
        ([ISOLATED, UNKNOWN], ["no_candidates", "no_vector"]),
    ],
)
def test_empty_success_distinguishes_missing_vectors_and_candidates(client, model_version, seeds, statuses):
    response = post_tfidf(client, seeds=seeds)
    assert response.status_code == 200
    data = response.json()
    assert data["recommendations"] == []
    assert data["seedResults"] == [
        {"seedId": seed, "status": status, "recommendationIds": []}
        for seed, status in zip(seeds, statuses)
    ]


@pytest.mark.parametrize(
    "overrides",
    [
        {"strategy": "hybrid"},
        {"seeds": []},
        {"seeds": ["invalid"]},
        {"excludeRecordings": ["invalid"]},
        {"limit": 0},
        {"limit": 31},
        {"limit": True},
    ],
)
def test_tag_route_rejects_invalid_input_before_loading_model(client, overrides):
    assert post_tfidf(client, **overrides).status_code == 422


def test_tag_route_requires_internal_auth_when_configured(client, monkeypatch):
    monkeypatch.setenv("GRAPHU_INTERNAL_API_TOKEN", "fixture-token")
    response = post_tfidf(client)
    assert response.status_code == 401
    assert response.json()["code"] == "INVALID_INTERNAL_AUTH"


def test_unconfigured_model_returns_unavailable(client):
    response = post_tfidf(client)
    assert response.status_code == 503
    assert response.json()["code"] == "TAG_MODEL_UNAVAILABLE"


def test_unpublished_model_returns_unavailable_then_loads_publication(client, model_dir):
    missing = post_tfidf(client)
    assert missing.status_code == 503
    assert missing.json()["code"] == "TAG_MODEL_UNAVAILABLE"

    version = build_from_records(RECORDS, model_dir, dataset_version=DATASET, shard_rows=2)
    published = post_tfidf(client)
    assert published.status_code == 200
    assert published.json()["modelVersion"] == version


def test_invalid_model_pointer_returns_safe_error(client, model_dir):
    (model_dir / "active.json").write_text("invalid JSON", encoding="utf-8")
    response = post_tfidf(client)
    assert response.status_code == 503
    assert response.json()["code"] == "TAG_MODEL_INVALID"
    assert str(model_dir) not in response.json()["detail"]


def test_corrupt_shard_at_initial_load_rejects_seed_without_vector(client, model_dir, model_version):
    publication = model_dir / "versions" / model_version
    metadata = json.loads((publication / "metadata.json").read_text(encoding="utf-8"))
    (publication / metadata["shards"][-1]["file"]).write_bytes(b"corrupt shard")

    response = post_tfidf(client, seeds=[UNTAGGED])
    assert response.status_code == 503
    assert response.json()["code"] == "TAG_MODEL_INVALID"


@pytest.mark.parametrize("dataset_version", [None, ""], ids=["null", "empty"])
def test_invalid_dataset_version_returns_invalid(client, model_dir, model_version, dataset_version):
    path = model_dir / "versions" / model_version / "metadata.json"
    metadata = json.loads(path.read_text(encoding="utf-8"))
    metadata["dataset_version"] = dataset_version
    path.write_text(json.dumps(metadata), encoding="utf-8")

    response = post_tfidf(client)
    assert response.status_code == 503
    assert response.json()["code"] == "TAG_MODEL_INVALID"


def test_corrupt_shard_returns_invalid_after_initial_load(client, model_dir, model_version):
    model = load_tag_model(model_dir)
    assert post_tfidf(client).status_code == 200
    shard = model_dir / "versions" / model_version / model.metadata["shards"][-1]["file"]
    shard.write_bytes(b"corrupt shard")

    response = post_tfidf(client)
    assert response.status_code == 503
    assert response.json()["code"] == "TAG_MODEL_INVALID"


def test_model_loaded_once_and_pinned_after_republication(client, model_dir, model_version, monkeypatch):
    loader = Mock(wraps=load_tag_model)
    monkeypatch.setattr(tag_recommendations, "load_tag_model", loader)
    first = post_tfidf(client)
    assert first.status_code == 200
    assert first.json()["modelVersion"] == model_version

    build_from_records([(ROCK_JAZZ_SEED, ["ambient"])], model_dir, dataset_version="fixture-v2")
    second = post_tfidf(client)
    assert second.status_code == 200
    assert second.json() == first.json()
    loader.assert_called_once()


def test_tfidf_strategy_enriches_songs_and_links_seed_results_to_graph(client, model_version, catalog):
    response = post_tfidf(
        client, RECOMMENDATIONS_ROUTE, seeds=[ROCK_JAZZ_SEED, ROCK_SEED, UNTAGGED],
        excludeRecordings=[EXCLUDED],
    )
    assert response.status_code == 200
    data = response.json()
    assert data["strategy"] == "tfidf_cosine"
    assert data["modelVersion"] == model_version
    assert data["datasetVersion"] == DATASET
    recommendations = {item["song"]["id"]: item for item in data["recommendations"]}
    assert set(recommendations) == {BEST, TIED, JAZZ_MATCH, ROCK_MATCH}
    item = recommendations[BEST]
    song, _, artist_id = catalog[BEST]
    assert item["song"] == song
    assert item["artistId"] == artist_id
    assert item["score"] == pytest.approx(1.0)
    assert item["seedIds"] == [ROCK_JAZZ_SEED, ROCK_SEED]
    assert item["signals"] == item["reasons"][0]["signals"] == []

    matched, rock_only, empty = data["seedResults"]
    assert matched["seedId"] == ROCK_JAZZ_SEED
    assert matched["title"] == catalog[ROCK_JAZZ_SEED][0]["title"]
    assert matched["status"] == "recommended"
    assert set(matched["recommendationIds"]) == {BEST, TIED, JAZZ_MATCH, ROCK_MATCH}
    assert rock_only["seedId"] == ROCK_SEED
    assert rock_only["status"] == "recommended"
    assert set(rock_only["recommendationIds"]) == {BEST, TIED, ROCK_MATCH}
    assert empty["seedId"] == UNTAGGED
    assert empty["status"] == "no_vector"
    assert empty["recommendationIds"] == []
    assert empty["message"] == "No se encontraron etiquetas aprovechables para esta canción."

    graph = data["graph"]
    nodes = {node["id"]: node for node in graph["nodes"]}
    status_node = f"status:{UNTAGGED}"
    assert nodes[status_node]["type"] == "status"
    assert nodes[status_node]["detail"] == empty["message"]

    expected_tags_by_song = {
        BEST: {ROCK_JAZZ_SEED: {"jazz", "rock"}, ROCK_SEED: {"rock"}},
        TIED: {ROCK_JAZZ_SEED: {"jazz", "rock"}, ROCK_SEED: {"rock"}},
        JAZZ_MATCH: {ROCK_JAZZ_SEED: {"jazz"}},
        ROCK_MATCH: {ROCK_JAZZ_SEED: {"rock"}, ROCK_SEED: {"rock"}},
    }
    expected_edges = {(f"seed:{UNTAGGED}", status_node)}
    for recording_id, expected_tags in expected_tags_by_song.items():
        recommendation = recommendations[recording_id]
        assert {reason["seedId"]: set(reason["sharedTags"]) for reason in recommendation["reasons"]} == expected_tags
        assert set(recommendation["sharedTags"]) == set().union(*expected_tags.values())
        for reason in recommendation["reasons"]:
            seed_id = reason["seedId"]
            artist_node = f"artist:{seed_id}:{recommendation['artistId']}:{recording_id}"
            assert nodes[artist_node]["score"] == reason["score"]
            expected_edges.add((artist_node, f"song:{recording_id}"))
            for tag in reason["sharedTags"]:
                tag_node = f"tag:{seed_id}:{tag}"
                expected_edges.update(((f"seed:{seed_id}", tag_node), (tag_node, artist_node)))

    assert {(edge["from"], edge["to"]) for edge in graph["edges"]} == expected_edges
    for result in data["seedResults"]:
        reached = reachable_from(graph, f"seed:{result['seedId']}")
        assert {node for node in reached if nodes[node]["type"] == "song"} == {
            f"song:{recording_id}" for recording_id in result["recommendationIds"]
        }


def test_tfidf_strategy_filters_candidates_before_applying_limit(client, model_version, catalog):
    response = post_tfidf(
        client, RECOMMENDATIONS_ROUTE, limit=2, allowExplicit=False,
        excludeArtists=[catalog[EXCLUDED][2]],
        excludeVersions=[{"artistId": catalog[BEST][2], "title": f" {catalog[BEST][0]['title'].upper()} "}],
        excludeRecordings=[ROCK_SEED],
        rejectedRecordingIds=[JAZZ_MATCH],
    )
    assert response.status_code == 200
    data = response.json()
    assert [item["song"]["id"] for item in data["recommendations"]] == [ROCK_MATCH]
    assert data["seedResults"][0]["recommendationIds"] == [ROCK_MATCH]
    assert {
        node["id"] for node in data["graph"]["nodes"] if node["id"].startswith("song:")
    } == {f"song:{ROCK_MATCH}"}


@pytest.mark.parametrize("use_obsolete_seed", [False, True], ids=["current-seed", "obsolete-seed"])
def test_tfidf_strategy_excludes_seed_under_both_catalog_ids(client, model_version, catalog, use_obsolete_seed):
    catalog[EXCLUDED] = catalog[ROCK_JAZZ_SEED]
    seed = EXCLUDED if use_obsolete_seed else ROCK_JAZZ_SEED

    response = post_tfidf(client, RECOMMENDATIONS_ROUTE, seeds=[seed], limit=1)
    assert response.status_code == 200
    data = response.json()
    assert [item["song"]["id"] for item in data["recommendations"]] == [BEST]
    assert data["seedResults"][0]["recommendationIds"] == [BEST]


@pytest.mark.parametrize("kind", ["album", "artist"])
def test_tfidf_projects_context_and_reports_origin(client, model_version, catalog, monkeypatch, kind):
    artist = {"type": "artist", "id": uid(700), "name": "Artista acreditado"}
    album = {"type": "album", "id": uid(701), "name": "Álbum de estudio"}
    tags = [" JAZZ ", "rock", "fuera del vocabulario"]
    sources = [(album, tags if kind == "album" else ["fuera del vocabulario"]), (artist, tags)]
    lookup = Mock(return_value=sources)
    monkeypatch.setattr(mb, "recording_tag_sources", lookup)
    response = post_tfidf(client, RECOMMENDATIONS_ROUTE, seeds=[UNTAGGED, ROCK_SEED],
                          limit=1, excludeRecordings=[ROCK_JAZZ_SEED], rejectedRecordingIds=[EXCLUDED])
    assert response.status_code == 200
    data = response.json()
    [item] = data["recommendations"]
    assert item["song"]["id"] == BEST
    reason, own = item["reasons"]
    assert reason["seedId"] == UNTAGGED
    assert reason["sharedTags"] == ["jazz", "rock"]
    assert reason["score"] == pytest.approx(1.0)
    source = album if kind == "album" else artist
    assert reason["tagSource"] == source
    assert source["name"] in data["seedResults"][0]["message"]
    assert own["tagSource"]["type"] == "recording"
    lookup.assert_called_once_with(UNTAGGED)


def test_tfidf_does_not_inherit_when_live_recording_has_own_tags(client, model_version, catalog, monkeypatch):
    monkeypatch.setattr(mb, "recording_tag_sources", lambda _id: [
        ({"type": "recording", "id": UNTAGGED, "name": "Grabación"}, ["fuera del vocabulario"]),
        ({"type": "album", "id": uid(701), "name": "Álbum"}, ["rock"]),
    ])
    response = post_tfidf(client, RECOMMENDATIONS_ROUTE, seeds=[UNTAGGED])
    assert response.status_code == 200
    assert response.json()["seedResults"][0]["status"] == "no_vector"


def test_tfidf_seed_alias_uses_canonical_vector_and_keeps_requested_id(client, model_version, catalog):
    catalog[UNTAGGED] = catalog[ROCK_JAZZ_SEED]
    response = post_tfidf(
        client, RECOMMENDATIONS_ROUTE, seeds=[UNTAGGED], limit=1, excludeRecordings=[EXCLUDED],
    )
    assert response.status_code == 200
    data = response.json()
    [recommendation] = data["recommendations"]
    assert recommendation["song"]["id"] == BEST
    assert recommendation["seedIds"] == [UNTAGGED]
    [reason] = recommendation["reasons"]
    assert reason["seedId"] == UNTAGGED
    assert reason["score"] == pytest.approx(1.0)
    assert set(reason["sharedTags"]) == {"jazz", "rock"}

    [result] = data["seedResults"]
    assert result["seedId"] == UNTAGGED
    assert result["status"] == "recommended"
    assert result["recommendationIds"] == [BEST]
    graph = data["graph"]
    assert {node["id"] for node in graph["nodes"] if node["type"] == "seed"} == {f"seed:{UNTAGGED}"}
    assert f"song:{BEST}" in reachable_from(graph, f"seed:{UNTAGGED}")


def test_hybrid_keeps_requested_seed_alias_and_excludes_canonical_recording(client, catalog, monkeypatch):
    similar_alias = uid(82)
    canonical_song, _, _ = catalog[ROCK_JAZZ_SEED]
    catalog[UNTAGGED] = catalog[ROCK_JAZZ_SEED]
    catalog[similar_alias] = catalog[ROCK_JAZZ_SEED]
    fresh_song, _, artist_id = catalog[BEST]
    monkeypatch.setattr(mb, "artists_by_tags", lambda _: [(artist_dict(artist_id, fresh_song["artist"]), {"rock": 1})])
    monkeypatch.setattr(mb, "album_tracks", lambda _: [canonical_song, fresh_song])
    similar = {**canonical_song, "id": similar_alias}
    monkeypatch.setattr(mb, "similar_songs", lambda _: ((similar, 0.9, artist_id),))
    resolver = Mock(wraps=mb.resolve_recording_ids)
    monkeypatch.setattr(mb, "resolve_recording_ids", resolver)

    response = client.post(RECOMMENDATIONS_ROUTE, json={"strategy": "hybrid", "seeds": [UNTAGGED], "limit": 2})
    assert response.status_code == 200
    resolver.assert_any_call({similar_alias})
    data = response.json()
    [recommendation] = data["recommendations"]
    assert recommendation["song"]["id"] == BEST
    assert recommendation["seedIds"] == [UNTAGGED]
    assert [reason["seedId"] for reason in recommendation["reasons"]] == [UNTAGGED]
    [result] = data["seedResults"]
    assert result["seedId"] == UNTAGGED
    assert result["status"] == "recommended"
    assert result["recommendationIds"] == [BEST]
    graph = data["graph"]
    assert {node["id"] for node in graph["nodes"] if node["type"] == "seed"} == {f"seed:{UNTAGGED}"}
    assert f"song:{BEST}" in reachable_from(graph, f"seed:{UNTAGGED}")


@pytest.mark.parametrize("field", ["excludeRecordings", "rejectedRecordingIds"])
@pytest.mark.parametrize("use_obsolete_exclusion", [False, True], ids=["current-id", "obsolete-id"])
def test_tfidf_strategy_applies_exclusions_to_catalog_identity(
    client, model_version, catalog, local_catalog_source, field, use_obsolete_exclusion,
):
    obsolete_id = uid(98)
    catalog[EXCLUDED] = catalog[BEST]
    catalog[obsolete_id] = catalog[BEST]
    excluded_id = obsolete_id if use_obsolete_exclusion else BEST

    response = post_tfidf(client, RECOMMENDATIONS_ROUTE, limit=1, **{field: [excluded_id]})
    assert response.status_code == 200
    data = response.json()
    assert [item["song"]["id"] for item in data["recommendations"]] == [TIED]
    assert data["seedResults"][0]["recommendationIds"] == [TIED]


def test_tfidf_strategy_resolves_hundreds_of_rejections_in_one_batch(
    client, model_version, catalog, local_catalog_source, monkeypatch,
):
    rejected = [uid(i) for i in range(1000, 1300)]
    resolved = {mbid: mbid for mbid in rejected}
    resolved[rejected[0]] = EXCLUDED
    resolved[BEST] = BEST
    resolver = Mock(return_value=resolved)
    profile = Mock(side_effect=catalog.__getitem__)
    monkeypatch.setattr(mb, "resolve_recording_ids", resolver)
    monkeypatch.setattr(mb, "recording_profile", profile)

    response = post_tfidf(
        client, RECOMMENDATIONS_ROUTE, limit=1, rejectedRecordingIds=rejected, excludeRecordings=[BEST],
    )
    assert response.status_code == 200
    resolver.assert_called_once_with(set(resolved), fallback_ids=set(rejected))
    profile_ids = {call.args[0] for call in profile.call_args_list}
    assert profile_ids.isdisjoint(resolved)
    assert [item["song"]["id"] for item in response.json()["recommendations"]] == [TIED]


def test_tfidf_local_rejections_are_applied_before_catalog_candidate_limit(
    client, model_dir, catalog, local_catalog_source, monkeypatch,
):
    candidates = [uid(i) for i in range(1000, 1031)]
    rejected = [uid(i) for i in range(2000, 2030)]
    resolved = dict(zip(rejected, candidates[:30]))
    records = [(ROCK_SEED, ["rock"]), *((mbid, ["rock"]) for mbid in candidates)]
    build_from_records(records, model_dir, dataset_version=DATASET)
    for mbid in candidates:
        catalog[mbid] = (song_dict(mbid, f"Rock {mbid[-4:]}", "Artist"), {"rock": 1}, uid(200))
    resolver = Mock(return_value=resolved)
    monkeypatch.setattr(mb, "resolve_recording_ids", resolver)

    response = post_tfidf(
        client, RECOMMENDATIONS_ROUTE, seeds=[ROCK_SEED], limit=1, rejectedRecordingIds=rejected,
    )
    assert response.status_code == 200
    assert [item["song"]["id"] for item in response.json()["recommendations"]] == [candidates[-1]]
    resolver.assert_any_call(set(rejected))


def test_tfidf_public_fallback_accepts_four_rejections_and_keeps_missing_ids(
    client, model_version, public_catalog, catalog_profiles,
):
    rejected = [uid(i) for i in range(1000, 1004)]
    seen = [uid(i) for i in range(1100, 1105)]
    catalog_profiles[rejected[0]] = catalog_profiles[EXCLUDED]

    response = post_tfidf(client, RECOMMENDATIONS_ROUTE, limit=1, rejectedRecordingIds=rejected, excludeRecordings=seen)
    assert response.status_code == 200
    assert sorted(call.args[0] for call in public_catalog.call_args_list) == [
        f"/recording/{mbid}" for mbid in rejected
    ]
    assert [item["song"]["id"] for item in response.json()["recommendations"]] == [BEST]


@pytest.mark.parametrize("strategy", ["hybrid", "tfidf_cosine"])
def test_public_catalog_allows_second_batch_with_more_than_four_seen(
    client, model_version, public_catalog, catalog_profiles, monkeypatch, strategy,
):
    album = [catalog_profiles[mbid][0] for mbid in (EXCLUDED, BEST)]
    monkeypatch.setattr(mb, "artists_by_tags", lambda _: [(artist_dict(uid(200), "Album artist"), {"rock": 1})])
    monkeypatch.setattr(mb, "album_tracks", lambda _: album)
    request = {"seeds": [ROCK_JAZZ_SEED], "strategy": strategy, "limit": 1}

    first = client.post(RECOMMENDATIONS_ROUTE, json=request)
    assert first.status_code == 200
    [first_item] = first.json()["recommendations"]
    first_id = first_item["song"]["id"]
    seen = [first_id, *(uid(i) for i in range(1100, 1104))]
    public_catalog.reset_mock()

    second = client.post(RECOMMENDATIONS_ROUTE, json={**request, "excludeRecordings": seen})
    assert second.status_code == 200
    [second_item] = second.json()["recommendations"]
    assert {first_id, second_item["song"]["id"]} == {EXCLUDED, BEST}
    public_catalog.assert_not_called()


@pytest.mark.parametrize("strategy", ["hybrid", "tfidf_cosine"])
def test_public_catalog_keeps_five_canonical_candidates_after_one_rejection(
    client, model_version, public_catalog, catalog_profiles, monkeypatch, strategy,
):
    rejected = uid(1000)
    catalog_profiles[rejected] = catalog_profiles[EXCLUDED]
    eligible = {BEST, TIED, JAZZ_MATCH, ROCK_SEED, ROCK_MATCH}
    songs_by_artist = {
        catalog_profiles[mbid][2]: catalog_profiles[mbid][0] for mbid in sorted(eligible | {EXCLUDED})
    }
    artists = [(artist_dict(artist_id, song["artist"]), {"rock": 1}) for artist_id, song in songs_by_artist.items()]
    monkeypatch.setattr(mb, "artists_by_tags", lambda _: artists)
    monkeypatch.setattr(mb, "album_tracks", lambda artist_id: [songs_by_artist[artist_id]])
    resolver = Mock(wraps=mb.resolve_recording_ids)
    monkeypatch.setattr(mb, "resolve_recording_ids", resolver)

    response = client.post(
        RECOMMENDATIONS_ROUTE,
        json={"strategy": strategy, "seeds": [ROCK_JAZZ_SEED], "limit": 5, "rejectedRecordingIds": [rejected]},
    )
    assert response.status_code == 200
    data = response.json()
    assert {item["song"]["id"] for item in data["recommendations"]} == eligible
    [result] = data["seedResults"]
    assert result["searchLimited"] is False
    resolver.assert_called_once_with({rejected})


@pytest.mark.parametrize(
    ("strategy", "code"),
    [("hybrid", "RECOMMENDATION_CATALOG_UNAVAILABLE"), ("tfidf_cosine", "TFIDF_CATALOG_UNAVAILABLE")],
)
@pytest.mark.parametrize("stage", ["resolve", "enrich"])
def test_recommendations_fail_without_public_fallback_when_pinned_local_catalog_fails(
    client, model_version, routed_catalog, monkeypatch, strategy, code, stage,
):
    profiles, _ = routed_catalog
    dsn = "postgresql://localhost/failover_fixture"
    seen = {uid(i) for i in range(1100, 1105)}
    ids = seen | {EXCLUDED}
    resolver = Mock(return_value={mbid: mbid for mbid in ids})
    if stage == "resolve":
        resolver.side_effect = psycopg.OperationalError("simulated connection loss in identity resolver")
    public_lookup = Mock(side_effect=AssertionError("Pinned local requests must not use the public catalog"))

    def fail_over():
        assert stage == "enrich"
        raise psycopg.OperationalError("simulated connection loss")

    def local_profile(_dsn, mbid):
        if mbid == BEST:
            fail_over()
        return profiles[mbid]

    monkeypatch.setenv("MUSICBRAINZ_DATABASE_URL", dsn)
    monkeypatch.setattr(mb.mb_db, "resolve_recording_ids", resolver)
    monkeypatch.setattr(mb.mb_db, "recording_profile", local_profile)
    monkeypatch.setattr(mb.mb_db, "album_tracks", lambda _dsn, _artist_id: fail_over())
    monkeypatch.setattr(mb, "_recording_profile_api", public_lookup)
    monkeypatch.setattr(mb, "_album_tracks_api", public_lookup)
    monkeypatch.setattr(mb, "_get", public_lookup)

    response = client.post(
        RECOMMENDATIONS_ROUTE,
        json={
            "strategy": strategy, "seeds": [ROCK_JAZZ_SEED], "limit": 1,
            "rejectedRecordingIds": [EXCLUDED], "excludeRecordings": sorted(seen),
        },
    )
    resolver.assert_called_once_with(dsn, ids)
    public_lookup.assert_not_called()
    assert response.status_code == 503
    data = response.json()
    assert data["code"] == (code if stage == "resolve" else "CATALOG_UNAVAILABLE")
    assert {"recommendations", "graph", "seedResults"}.isdisjoint(data)


@pytest.mark.parametrize(
    ("strategy", "code"),
    [("hybrid", "RECOMMENDATION_CATALOG_UNAVAILABLE"), ("tfidf_cosine", "TFIDF_CATALOG_UNAVAILABLE")],
)
def test_recommendations_resolve_seen_alias_when_local_catalog_recovers_mid_snapshot(
    model_version, catalog_profiles, concurrent_catalog_change, monkeypatch, strategy, code,
):
    pause_request, post = concurrent_catalog_change
    alias = uid(80)
    dsn = "postgresql://localhost/recovery_fixture"
    local_available = False
    resolving = False
    paused = False
    active_source = mb.active_source
    resolve_exclusions = recommendation_common.resolve_recording_exclusions
    public_lookup = Mock(side_effect=AssertionError("Seen IDs must not query the public catalog"))
    local_resolver = Mock(return_value={alias: EXCLUDED})

    def source_at_snapshot():
        nonlocal paused
        source = active_source()
        if resolving and not paused:
            assert source == "public_api"
            paused = True
            pause_request()
        return source

    def resolve_with_pause(seen, rejected):
        nonlocal resolving
        resolving = True
        try:
            return resolve_exclusions(seen, rejected)
        finally:
            resolving = False

    def recover_catalog():
        nonlocal local_available
        local_available = True
        assert mb.is_local_db_active(force=True) is True

    first_song, _, _ = catalog_profiles[EXCLUDED]
    fresh_song, _, artist_id = catalog_profiles[BEST]
    monkeypatch.setenv("MUSICBRAINZ_DATABASE_URL", dsn)
    monkeypatch.setenv("MUSICBRAINZ_ALLOW_PUBLIC_FALLBACK", "true")
    monkeypatch.setattr(mb, "is_local_db_active", CATALOG_LOCAL_DB_ACTIVE)
    monkeypatch.setattr(mb, "active_source", source_at_snapshot)
    monkeypatch.setattr(mb, "resolve_recording_ids", CATALOG_RESOLVE_IDS)
    monkeypatch.setattr(mb.mb_db, "is_active", lambda _: local_available)
    monkeypatch.setattr(mb.mb_db, "resolve_recording_ids", local_resolver)
    monkeypatch.setattr(mb, "_get", public_lookup)
    monkeypatch.setattr(recommendation_common, "resolve_recording_exclusions", resolve_with_pause)
    monkeypatch.setattr(mb, "artists_by_tags", lambda _: [(artist_dict(artist_id, fresh_song["artist"]), {"rock": 1})])
    monkeypatch.setattr(mb, "album_tracks", lambda _: [first_song, fresh_song])
    assert mb.active_source() == "public_api"

    response = post(
        {"strategy": strategy, "seeds": [ROCK_JAZZ_SEED], "limit": 1, "excludeRecordings": [alias]},
        recover_catalog,
    )
    data = response.json()
    if response.status_code == 200:
        assert [item["song"]["id"] for item in data["recommendations"]] == [BEST]
        local_resolver.assert_called_once_with(dsn, {alias})
    else:
        assert response.status_code == 503
        assert data["code"] == code
        assert {"recommendations", "graph", "seedResults"}.isdisjoint(data)
    public_lookup.assert_not_called()


@pytest.mark.parametrize(
    ("strategy", "code"),
    [("hybrid", "RECOMMENDATION_CATALOG_UNAVAILABLE"), ("tfidf_cosine", "TFIDF_CATALOG_UNAVAILABLE")],
)
def test_recommendations_pin_one_local_dsn_across_identity_and_enrichment(
    model_version, routed_catalog, concurrent_catalog_change, monkeypatch, caplog, strategy, code,
):
    profiles, songs = routed_catalog
    pause_request, post = concurrent_catalog_change
    rejected = uid(80)
    dsn_a = "postgresql://fixture-user-a:fixture-secret-a@localhost/catalog_a"
    dsn_b = "postgresql://fixture-user-b:fixture-secret-b@localhost/catalog_b"
    resolve_exclusions = recommendation_common.resolve_recording_exclusions
    paused = False
    operations = []
    public_lookup = Mock(side_effect=AssertionError("Pinned local requests must not use the public catalog"))
    caplog.set_level("INFO")

    def db_resolve(dsn, ids):
        assert dsn in (dsn_a, dsn_b)
        assert mb._resolved_dsn() == dsn_b
        operations.append(("resolve", dsn))
        canonical = EXCLUDED if dsn == dsn_a else BEST
        return {mbid: canonical if mbid == rejected else mbid for mbid in ids}

    def pause_then_resolve(seen, rejected_ids):
        nonlocal paused
        if not paused:
            paused = True
            pause_request()
        return resolve_exclusions(seen, rejected_ids)

    def switch_dsn():
        monkeypatch.setenv("MUSICBRAINZ_DATABASE_URL", dsn_b)
        assert mb.is_local_db_active(force=True) is True

    def candidate_read(dsn, result):
        assert mb._resolved_dsn() == dsn_b
        operations.append(("enrich", dsn))
        monkeypatch.setenv("MUSICBRAINZ_DATABASE_URL", dsn_a)
        return result

    def db_profile(dsn, mbid):
        if mbid == ROCK_JAZZ_SEED:
            operations.append(("seed", dsn))
            return profiles[mbid]
        return candidate_read(dsn, profiles[mbid])

    monkeypatch.setenv("MUSICBRAINZ_DATABASE_URL", dsn_a)
    monkeypatch.setattr(mb.mb_db, "resolve_recording_ids", db_resolve)
    monkeypatch.setattr(mb.mb_db, "recording_profile", db_profile)
    monkeypatch.setattr(mb.mb_db, "album_tracks", lambda dsn, _: candidate_read(dsn, songs))
    monkeypatch.setattr(mb, "_get", public_lookup)
    monkeypatch.setattr(mb, "_recording_profile_api", public_lookup)
    monkeypatch.setattr(mb, "_album_tracks_api", public_lookup)
    monkeypatch.setattr(recommendation_common, "resolve_recording_exclusions", pause_then_resolve)

    response = post(
        {"strategy": strategy, "seeds": [ROCK_JAZZ_SEED], "limit": 1, "rejectedRecordingIds": [rejected]},
        switch_dsn,
    )
    public_lookup.assert_not_called()
    data = response.json()
    if response.status_code == 200:
        assert [item["song"]["id"] for item in data["recommendations"]] == [BEST]
        assert operations == [("seed", dsn_a), ("resolve", dsn_a), ("enrich", dsn_a)]
        assert mb._resolved_dsn() == dsn_a
    else:
        assert response.status_code == 503
        assert data["code"] == code
        assert {"recommendations", "graph", "seedResults"}.isdisjoint(data)
    for fragment in ("fixture-user-a", "fixture-user-b", "fixture-secret-a", "fixture-secret-b", dsn_a, dsn_b):
        assert fragment not in response.text
        assert fragment not in caplog.text


@pytest.mark.parametrize("strategy", ["hybrid", "tfidf_cosine"])
def test_recommendations_keep_pinned_public_source_after_local_recovery(
    model_version, routed_catalog, concurrent_catalog_change, monkeypatch, strategy,
):
    pause_request, post = concurrent_catalog_change
    dsn = "postgresql://localhost/public_pin_fixture"
    rejected = uid(80)
    resolve_exclusions = recommendation_common.resolve_recording_exclusions
    public_lookup = Mock(return_value={"id": EXCLUDED})
    local_lookup = Mock(side_effect=AssertionError("Pinned public requests must not read the local catalog"))

    def resolve_after_recovery(seen, rejected_ids):
        pause_request()
        return resolve_exclusions(seen, rejected_ids)

    def recover_catalog():
        monkeypatch.setenv("MUSICBRAINZ_DATABASE_URL", dsn)
        assert mb.is_local_db_active(force=True) is True

    monkeypatch.setenv("MUSICBRAINZ_DATABASE_URL", "")
    monkeypatch.setattr(recommendation_common, "resolve_recording_exclusions", resolve_after_recovery)
    monkeypatch.setattr(mb, "_get", public_lookup)
    monkeypatch.setattr(mb.mb_db, "resolve_recording_ids", local_lookup)
    monkeypatch.setattr(mb.mb_db, "recording_profile", local_lookup)
    monkeypatch.setattr(mb.mb_db, "album_tracks", local_lookup)

    response = post(
        {"strategy": strategy, "seeds": [ROCK_JAZZ_SEED], "limit": 1, "rejectedRecordingIds": [rejected]},
        recover_catalog,
    )
    assert response.status_code == 200
    assert [item["song"]["id"] for item in response.json()["recommendations"]] == [BEST]
    public_lookup.assert_called_once_with(f"/recording/{rejected}")
    local_lookup.assert_not_called()


@pytest.mark.parametrize(
    ("strategy", "code"),
    [("hybrid", "RECOMMENDATION_CATALOG_UNAVAILABLE"), ("tfidf_cosine", "TFIDF_CATALOG_UNAVAILABLE")],
)
def test_recommendations_keep_pinned_local_source_while_dsn_is_temporarily_empty(
    model_version, routed_catalog, concurrent_catalog_change, monkeypatch, strategy, code,
):
    profiles, songs = routed_catalog
    pause_request, post = concurrent_catalog_change
    dsn = "postgresql://localhost/temporary_dsn_fixture"
    public_read = Mock(side_effect=AssertionError("Pinned local requests must not use the public catalog"))

    def candidate_read(candidate_dsn, result):
        assert mb._resolved_dsn() == ""
        assert candidate_dsn == dsn
        monkeypatch.setenv("MUSICBRAINZ_DATABASE_URL", dsn)
        return result

    def album(artist_id):
        pause_request()
        return CATALOG_ALBUM_TRACKS.__wrapped__(artist_id)

    def profile(mbid):
        if mbid == BEST:
            pause_request()
        return CATALOG_RECORDING_PROFILE.__wrapped__(mbid)

    def local_profile(candidate_dsn, mbid):
        if mbid == BEST:
            return candidate_read(candidate_dsn, profiles[mbid])
        return profiles[mbid]

    monkeypatch.setenv("MUSICBRAINZ_DATABASE_URL", dsn)
    monkeypatch.setattr(mb, "album_tracks", album)
    monkeypatch.setattr(mb, "recording_profile", profile)
    monkeypatch.setattr(mb.mb_db, "album_tracks", lambda candidate_dsn, _: candidate_read(candidate_dsn, songs))
    monkeypatch.setattr(mb.mb_db, "recording_profile", local_profile)
    monkeypatch.setattr(mb, "_album_tracks_api", public_read)
    monkeypatch.setattr(mb, "_recording_profile_api", public_read)

    response = post(
        {"strategy": strategy, "seeds": [ROCK_JAZZ_SEED], "limit": 1, "rejectedRecordingIds": [EXCLUDED]},
        lambda: monkeypatch.setenv("MUSICBRAINZ_DATABASE_URL", ""),
    )
    public_read.assert_not_called()
    data = response.json()
    if response.status_code == 200:
        assert [item["song"]["id"] for item in data["recommendations"]] == [BEST]
        assert mb._resolved_dsn() == dsn
    else:
        assert response.status_code == 503
        assert data["code"] == code
        assert {"recommendations", "graph", "seedResults"}.isdisjoint(data)


@pytest.mark.parametrize(
    ("strategy", "code"),
    [("hybrid", "RECOMMENDATION_CATALOG_UNAVAILABLE"), ("tfidf_cosine", "TFIDF_CATALOG_UNAVAILABLE")],
)
def test_recommendations_do_not_reuse_seen_mapping_after_public_resolution_and_local_recovery(
    model_version, routed_catalog, concurrent_catalog_change, monkeypatch, strategy, code,
):
    pause_request, post = concurrent_catalog_change
    dsn = "postgresql://localhost/seen_recovery_fixture"
    alias = uid(80)
    local_available = False
    resolve_exclusions = recommendation_common.resolve_recording_exclusions
    local_resolver = Mock(return_value={alias: EXCLUDED})
    public_lookup = Mock(side_effect=AssertionError("Seen IDs must not query the public catalog"))
    resolved_in_public = False

    def resolve_then_pause(seen, rejected):
        nonlocal resolved_in_public
        result = resolve_exclusions(seen, rejected)
        if not resolved_in_public:
            assert mb.active_source() == "public_api"
            resolved_in_public = True
            pause_request()
        return result

    def recover_catalog():
        nonlocal local_available
        local_available = True
        assert mb.is_local_db_active(force=True) is True

    monkeypatch.setenv("MUSICBRAINZ_DATABASE_URL", dsn)
    monkeypatch.setattr(mb.mb_db, "is_active", lambda _: local_available)
    monkeypatch.setattr(mb.mb_db, "resolve_recording_ids", local_resolver)
    monkeypatch.setattr(mb, "_get", public_lookup)
    monkeypatch.setattr(recommendation_common, "resolve_recording_exclusions", resolve_then_pause)

    response = post(
        {"strategy": strategy, "seeds": [ROCK_JAZZ_SEED], "limit": 1, "excludeRecordings": [alias]},
        recover_catalog,
    )
    data = response.json()
    if response.status_code == 200:
        assert [item["song"]["id"] for item in data["recommendations"]] == [BEST]
        local_resolver.assert_any_call(dsn, {alias})
    else:
        assert response.status_code == 503
        assert data["code"] == code
        assert {"recommendations", "graph", "seedResults"}.isdisjoint(data)
    public_lookup.assert_not_called()


@pytest.mark.parametrize("strategy", ["hybrid", "tfidf_cosine"])
@pytest.mark.parametrize("stale_operation", ["query", "health-probe"])
def test_late_failure_of_old_dsn_does_not_disrupt_healthy_recommendations(
    client, model_version, routed_catalog, monkeypatch, strategy, stale_operation,
):
    profiles, songs = routed_catalog
    dsn_a = "postgresql://localhost/old_catalog_fixture"
    dsn_b = "postgresql://localhost/new_catalog_fixture"
    old_operation_started = Barrier(2, timeout=15)
    healthy_query_started = Barrier(2, timeout=15)
    release_old_operation = Barrier(2, timeout=15)
    release_healthy_query = Barrier(2, timeout=15)

    def wait_for_catalog_change():
        old_operation_started.wait()
        release_old_operation.wait()

    def probe(dsn):
        if stale_operation == "health-probe" and dsn == dsn_a:
            wait_for_catalog_change()
            return False
        return True

    def query_candidate(dsn, result):
        if dsn == dsn_a:
            assert stale_operation == "query"
            wait_for_catalog_change()
            raise psycopg.OperationalError("simulated late failure of old catalog")
        assert dsn == dsn_b
        healthy_query_started.wait()
        release_healthy_query.wait()
        return result

    def profile(dsn, mbid):
        return query_candidate(dsn, profiles[mbid]) if mbid == BEST else profiles[mbid]

    monkeypatch.setenv("MUSICBRAINZ_DATABASE_URL", dsn_a)
    monkeypatch.setattr(mb.mb_db, "is_active", probe)
    monkeypatch.setattr(mb.mb_db, "recording_profile", profile)
    monkeypatch.setattr(mb.mb_db, "album_tracks", lambda dsn, _: query_candidate(dsn, songs))
    payload = {"strategy": strategy, "seeds": [ROCK_JAZZ_SEED], "limit": 1}

    with ThreadPoolExecutor(max_workers=2) as executor:
        old_request = executor.submit(client.post, RECOMMENDATIONS_ROUTE, json={**payload, "excludeRecordings": [EXCLUDED]})
        old_operation_started.wait()
        monkeypatch.setenv("MUSICBRAINZ_DATABASE_URL", dsn_b)
        assert mb.active_source() == "local_db"
        healthy_request = executor.submit(
            client.post, RECOMMENDATIONS_ROUTE, json={**payload, "rejectedRecordingIds": [EXCLUDED]},
        )
        healthy_query_started.wait()
        try:
            healthy_revision = mb.catalog_source_revision()
            release_old_operation.wait()
            obsolete_response = old_request.result(timeout=15)
            assert mb.catalog_source_revision() == healthy_revision
            assert mb.active_source() == "local_db"
        finally:
            release_healthy_query.wait()
        response = healthy_request.result(timeout=15)

    if stale_operation == "health-probe":
        assert obsolete_response.status_code == 503
        assert {"recommendations", "graph", "seedResults"}.isdisjoint(obsolete_response.json())
    assert response.status_code == 200
    assert [item["song"]["id"] for item in response.json()["recommendations"]] == [BEST]


def test_tfidf_public_fallback_rejects_five_rejections_without_individual_lookups(client, model_version, public_catalog):
    rejected = [uid(i) for i in range(1000, 1005)]

    response = post_tfidf(client, RECOMMENDATIONS_ROUTE, rejectedRecordingIds=rejected)
    assert response.status_code == 503
    data = response.json()
    assert data["code"] == "TFIDF_LOCAL_CATALOG_REQUIRED"
    assert "cuatro rechazos" in data["detail"]
    assert "catálogo local" in data["detail"]
    assert {"recommendations", "graph", "seedResults"}.isdisjoint(data)
    public_catalog.assert_not_called()


def test_tfidf_public_fallback_reports_failed_rejection_lookup(client, model_version, public_catalog):
    rejected = uid(1000)
    get = public_catalog.side_effect

    def failing_get(path, **params):
        if path == f"/recording/{rejected}":
            raise mb.MusicBrainzError("private upstream diagnostic", 503)
        return get(path, **params)

    public_catalog.side_effect = failing_get
    response = post_tfidf(client, RECOMMENDATIONS_ROUTE, rejectedRecordingIds=[rejected])
    assert response.status_code == 503
    data = response.json()
    assert data["code"] == "TFIDF_CATALOG_UNAVAILABLE"
    assert {"recommendations", "graph", "seedResults"}.isdisjoint(data)
    assert "private upstream diagnostic" not in response.text
    public_catalog.assert_called_once_with(f"/recording/{rejected}")


def test_public_catalog_redirects_each_consume_a_rate_limited_request(monkeypatch):
    alias, intermediate, canonical = (uid(i) for i in range(80, 83))
    requests = []
    now = 100.0

    def sleep(seconds):
        nonlocal now
        now += seconds

    def handle(request):
        mbid = request.url.path.rsplit("/", 1)[-1]
        requests.append((mbid, now, dict(request.url.params)))
        if mbid == alias:
            return httpx.Response(301, headers={"Location": f"{mb.API}/recording/{intermediate}"})
        if mbid == intermediate:
            return httpx.Response(301, headers={"Location": f"/ws/2/recording/{canonical}"})
        return httpx.Response(200, json={"id": canonical})

    monkeypatch.setattr(mb, "time", SimpleNamespace(monotonic=lambda: now, sleep=sleep))
    monkeypatch.setattr(mb, "_last_request", 0.0)
    with httpx.Client(base_url=mb.API, transport=httpx.MockTransport(handle)) as transport_client:
        monkeypatch.setattr(mb, "_client", transport_client)
        assert CATALOG_GET(f"/recording/{alias}", inc="tags") == {"id": canonical}
        assert CATALOG_GET(f"/recording/{canonical}") == {"id": canonical}

    assert [mbid for mbid, _, _ in requests] == [alias, intermediate, canonical, canonical]
    assert [params for _, _, params in requests] == [{"fmt": "json", "inc": "tags"}] * 3 + [{"fmt": "json"}]
    times = [sent_at for _, sent_at, _ in requests]
    assert all(later - earlier >= 1 for earlier, later in zip(times, times[1:]))


def test_hybrid_resolves_rejected_alias_despite_stale_profile_cache(client, monkeypatch):
    alias, canonical = uid(80), uid(81)
    canonical_song = song_dict(canonical, "Merged recording", "Artist")
    fresh_song = song_dict(BEST, "Fresh recording", "Artist")
    artist_id = uid(200)
    current_id = alias

    def get(path, **_params):
        if path == f"/recording/{alias}":
            return {"id": current_id, "title": "Merged recording"}
        assert path == f"/recording/{ROCK_JAZZ_SEED}"
        return {"id": ROCK_JAZZ_SEED, "title": "Seed", "tags": [{"name": "rock", "count": 1}]}

    lookup = Mock(side_effect=get)
    monkeypatch.setenv("MUSICBRAINZ_ALLOW_PUBLIC_FALLBACK", "true")
    monkeypatch.setattr(mb, "resolve_recording_ids", CATALOG_RESOLVE_IDS)
    monkeypatch.setattr(mb, "_get", lookup)
    monkeypatch.setattr(mb, "artists_by_tags", lambda _: [(artist_dict(artist_id, "Artist"), {"rock": 1})])
    monkeypatch.setattr(mb, "album_tracks", lambda _: [canonical_song, fresh_song])
    assert mb.recording_profile(alias)[0]["id"] == alias
    current_id = canonical
    assert mb.recording_profile(alias)[0]["id"] == alias
    lookup.reset_mock()

    response = client.post(
        RECOMMENDATIONS_ROUTE, json={"seeds": [ROCK_JAZZ_SEED], "limit": 2, "rejectedRecordingIds": [alias]},
    )
    assert response.status_code == 200
    assert [item["song"]["id"] for item in response.json()["recommendations"]] == [BEST]
    lookup.assert_any_call(f"/recording/{alias}")


def test_hybrid_refreshes_cached_artist_tags_only_with_pinned_catalog(client, monkeypatch):
    seed_artist, rock_artist, jazz_artist = map(uid, range(200, 203))
    artist_tag = "rock"
    artist_lookups = []

    def get(path, **_params):
        if path == f"/artist/{seed_artist}":
            artist_lookups.append(artist_tag)
            return {"tags": [{"name": artist_tag, "count": 5}]}
        if path == f"/recording/{EXCLUDED}":
            return {"id": EXCLUDED}
        assert path == f"/recording/{ROCK_JAZZ_SEED}"
        return {
            "id": ROCK_JAZZ_SEED,
            "title": "Seed",
            "artist-credit": [{"name": "Seed artist", "artist": {"id": seed_artist}}],
        }

    artists_by_tag = {"rock": rock_artist, "jazz": jazz_artist}
    albums = {
        rock_artist: [song_dict(ROCK_MATCH, "Rock match", "Rock artist")],
        jazz_artist: [song_dict(JAZZ_MATCH, "Jazz match", "Jazz artist")],
    }
    monkeypatch.setattr(mb, "_get", get)
    monkeypatch.setattr(mb, "resolve_recording_ids", CATALOG_RESOLVE_IDS)
    monkeypatch.setattr(
        mb, "artists_by_tags",
        lambda tags: [(artist_dict(artists_by_tag[tags[0]], f"{tags[0]} artist"), {tags[0]: 5})],
    )
    monkeypatch.setattr(mb, "album_tracks", albums.__getitem__)
    assert mb._artist_tags(seed_artist) == {"rock": 5}
    artist_tag = "jazz"
    payload = {"strategy": "hybrid", "seeds": [ROCK_JAZZ_SEED], "limit": 1}

    unpinned = client.post(RECOMMENDATIONS_ROUTE, json=payload)
    assert unpinned.status_code == 200
    assert [item["song"]["id"] for item in unpinned.json()["recommendations"]] == [ROCK_MATCH]
    assert artist_lookups == ["rock"]

    pinned = client.post(RECOMMENDATIONS_ROUTE, json={**payload, "rejectedRecordingIds": [EXCLUDED]})
    assert pinned.status_code == 200
    assert [item["song"]["id"] for item in pinned.json()["recommendations"]] == [JAZZ_MATCH]
    assert artist_lookups == ["rock", "jazz"]


@pytest.mark.parametrize("pinned", [False, True], ids=["unpinned", "pinned"])
@pytest.mark.parametrize(
    "malformed",
    [{}, {"recordings": [{}]}, {"recordings": [{"id": TIED, "releases": [None]}]}],
    ids=["missing-recordings", "missing-recording-id", "null-release"],
)
def test_hybrid_handles_malformed_public_album_response(client, catalog, monkeypatch, pinned, malformed):
    broken_artist, healthy_artist = uid(200), uid(201)
    album_lookups = []

    def get(path, *, query, **_params):
        assert path == "/recording"
        if query.startswith(f"arid:{broken_artist} "):
            album_lookups.append(broken_artist)
            return malformed
        assert query.startswith(f"arid:{healthy_artist} ")
        album_lookups.append(healthy_artist)
        return {
            "recordings": [{
                "id": BEST, "title": "Healthy recording",
                "artist-credit": [{"name": "Healthy artist"}],
                "releases": [{
                    "title": "Official album", "status": "Official",
                    "release-group": {"primary-type": "Album", "secondary-types": []},
                }],
            }],
        }

    monkeypatch.setattr(mb, "_get", get)
    monkeypatch.setattr(mb, "album_tracks", CATALOG_ALBUM_TRACKS)
    monkeypatch.setattr(
        mb, "artists_by_tags",
        lambda _: [
            (artist_dict(healthy_artist, "Healthy artist"), {"rock": 5}),
            (artist_dict(broken_artist, "Broken artist"), {"rock": 5}),
        ],
    )
    payload = {"strategy": "hybrid", "seeds": [ROCK_JAZZ_SEED], "limit": 2}
    if pinned:
        payload["rejectedRecordingIds"] = [EXCLUDED]

    response = client.post(RECOMMENDATIONS_ROUTE, json=payload)
    assert broken_artist in album_lookups
    data = response.json()
    if pinned:
        assert response.status_code == 503
        assert data["code"] == "CATALOG_UNAVAILABLE"
        assert {"recommendations", "graph", "seedResults"}.isdisjoint(data)
    else:
        assert response.status_code == 200
        assert [item["song"]["id"] for item in data["recommendations"]] == [BEST]


@pytest.mark.parametrize("payload", [[], None], ids=["list", "null"])
def test_public_catalog_get_rejects_non_dict_json_root(monkeypatch, payload):
    monkeypatch.setattr(mb, "time", SimpleNamespace(monotonic=lambda: 100.0, sleep=lambda _seconds: None))
    monkeypatch.setattr(mb, "_last_request", 0.0)
    with httpx.Client(
        base_url=mb.API,
        transport=httpx.MockTransport(lambda _request: httpx.Response(200, json=payload)),
    ) as transport_client:
        monkeypatch.setattr(mb, "_client", transport_client)
        with pytest.raises(mb.MusicBrainzError) as exc_info:
            CATALOG_GET(f"/recording/{ROCK_JAZZ_SEED}")

    assert exc_info.value.status == 503
    assert exc_info.value.code == "CATALOG_UNAVAILABLE"


@pytest.mark.parametrize("strategy", ["hybrid", "tfidf_cosine"])
@pytest.mark.parametrize(
    "malformed",
    [
        [],
        None,
        {"id": ROCK_JAZZ_SEED, "title": "Seed", "tags": [None]},
        {"id": ROCK_JAZZ_SEED, "title": "Seed", "artist-credit": [{"name": "Seed", "artist": {"id": uid(200)}}]},
    ],
    ids=["list", "null", "recording-null-tag", "artist-null-tag"],
)
def test_pinned_recommendations_return_503_on_malformed_recording_profile(
    client, model_version, monkeypatch, strategy, malformed,
):
    seed_artist = uid(200)

    def get(path, **_params):
        if path == f"/recording/{EXCLUDED}":
            return {"id": EXCLUDED}
        if path == f"/artist/{seed_artist}":
            return {"tags": [None]}
        assert path == f"/recording/{ROCK_JAZZ_SEED}"
        return malformed

    monkeypatch.setattr(mb, "_get", get)
    monkeypatch.setattr(mb, "resolve_recording_ids", CATALOG_RESOLVE_IDS)

    response = client.post(
        RECOMMENDATIONS_ROUTE,
        json={"strategy": strategy, "seeds": [ROCK_JAZZ_SEED], "limit": 1, "rejectedRecordingIds": [EXCLUDED]},
    )
    assert response.status_code == 503
    data = response.json()
    assert data["code"] == "CATALOG_UNAVAILABLE"
    assert {"recommendations", "graph", "seedResults"}.isdisjoint(data)


@pytest.mark.parametrize("strategy", ["hybrid", "tfidf_cosine"])
@pytest.mark.parametrize(
    "malformed",
    [
        {"id": ROCK_JAZZ_SEED, "title": "Seed", "tags": [None]},
        {"id": ROCK_JAZZ_SEED, "title": "Seed", "releases": [None]},
    ],
    ids=["null-tag", "null-release"],
)
def test_unpinned_recommendations_return_503_on_malformed_recording_profile(
    client, model_version, monkeypatch, strategy, malformed,
):
    def get(path, **_params):
        assert path == f"/recording/{ROCK_JAZZ_SEED}"
        return malformed

    monkeypatch.setattr(mb, "_get", get)

    response = client.post(
        RECOMMENDATIONS_ROUTE,
        json={"strategy": strategy, "seeds": [ROCK_JAZZ_SEED], "limit": 1},
    )
    assert response.status_code == 503
    data = response.json()
    assert data["code"] == ("RECOMMENDATION_CATALOG_UNAVAILABLE" if strategy == "hybrid" else "TFIDF_SEED_UNAVAILABLE")
    assert {"recommendations", "graph", "seedResults"}.isdisjoint(data)


@pytest.mark.parametrize("strategy", ["hybrid", "tfidf_cosine"])
@pytest.mark.parametrize(
    "malformed",
    [
        {"id": BEST, "tags": [None]},
        {"id": BEST, "releases": [None]},
    ],
    ids=["null-tag", "null-release"],
)
def test_unpinned_allow_explicit_false_returns_503_on_malformed_recording_check(
    client, model_version, catalog, monkeypatch, strategy, malformed,
):
    song, _, artist_id = catalog[BEST]

    def get(path, **_params):
        assert path.startswith("/recording/")
        return malformed

    monkeypatch.setattr(mb, "recording_check", CATALOG_RECORDING_CHECK)
    monkeypatch.setattr(mb, "artists_by_tags", lambda _: [(artist_dict(artist_id, song["artist"]), {"rock": 1})])
    monkeypatch.setattr(mb, "album_tracks", lambda _: [song])
    monkeypatch.setattr(mb, "_get", get)

    response = client.post(
        RECOMMENDATIONS_ROUTE,
        json={"strategy": strategy, "seeds": [ROCK_JAZZ_SEED], "limit": 1, "allowExplicit": False},
    )
    assert response.status_code == 503
    data = response.json()
    assert data["code"] == ("RECOMMENDATION_CATALOG_UNAVAILABLE" if strategy == "hybrid" else "TFIDF_CATALOG_UNAVAILABLE")
    assert {"recommendations", "graph", "seedResults"}.isdisjoint(data)


@pytest.mark.parametrize("protection", ["rejection", "seed"])
def test_hybrid_refreshes_cached_album_after_recording_merge(client, monkeypatch, protection):
    alias, canonical, artist_id = uid(80), uid(81), uid(200)
    current_id = alias

    def album(_artist_id):
        return [song_dict(current_id, "Merged recording", "Artist"), song_dict(BEST, "Fresh recording", "Artist")]

    fetch_album = Mock(side_effect=album)
    monkeypatch.setenv("MUSICBRAINZ_ALLOW_PUBLIC_FALLBACK", "true")
    monkeypatch.setattr(mb, "resolve_recording_ids", CATALOG_RESOLVE_IDS)
    monkeypatch.setattr(mb, "album_tracks", CATALOG_ALBUM_TRACKS)
    monkeypatch.setattr(mb, "_album_tracks_api", fetch_album)
    monkeypatch.setattr(
        mb, "recording_profile", lambda mbid: (song_dict(mbid, "Seed", "Seed artist"), {"rock": 1}, uid(201)),
    )
    monkeypatch.setattr(mb, "_get", lambda path: {"id": path.removeprefix("/recording/")})
    monkeypatch.setattr(mb, "artists_by_tags", lambda _: [(artist_dict(artist_id, "Artist"), {"rock": 1})])
    assert mb.album_tracks(artist_id)[0]["id"] == alias
    current_id = canonical
    assert mb.album_tracks(artist_id)[0]["id"] == alias
    fetch_album.reset_mock()

    request = (
        {"seeds": [ROCK_JAZZ_SEED], "rejectedRecordingIds": [canonical]}
        if protection == "rejection" else {"seeds": [canonical]}
    )
    response = client.post(RECOMMENDATIONS_ROUTE, json={**request, "limit": 2})
    assert response.status_code == 200
    assert [item["song"]["id"] for item in response.json()["recommendations"]] == [BEST]
    fetch_album.assert_called_once_with(artist_id)


def test_tfidf_refreshes_cached_candidate_profile_after_merge_with_rejection(client, model_version, monkeypatch):
    alias, canonical = EXCLUDED, uid(81)
    current_id = alias

    def profile(mbid):
        song_id = current_id if mbid == alias else mbid
        return song_dict(song_id, f"Track {mbid[-4:]}", "Artist"), {"rock": 1}, uid(200)

    fetch_profile = Mock(side_effect=profile)
    monkeypatch.setenv("MUSICBRAINZ_ALLOW_PUBLIC_FALLBACK", "true")
    monkeypatch.setattr(mb, "resolve_recording_ids", CATALOG_RESOLVE_IDS)
    monkeypatch.setattr(mb, "_recording_profile_api", fetch_profile)
    monkeypatch.setattr(mb, "_get", lambda path: {"id": path.removeprefix("/recording/")})
    assert mb.recording_profile(alias)[0]["id"] == alias
    current_id = canonical
    assert mb.recording_profile(alias)[0]["id"] == alias
    fetch_profile.reset_mock()

    response = post_tfidf(client, RECOMMENDATIONS_ROUTE, limit=1, rejectedRecordingIds=[canonical])
    assert response.status_code == 200
    assert [item["song"]["id"] for item in response.json()["recommendations"]] == [BEST]
    fetch_profile.assert_any_call(alias)


def test_tfidf_strategy_counts_distinct_canonical_recordings_towards_limit(client, model_version, catalog):
    catalog[EXCLUDED] = catalog[TIED]
    catalog[BEST] = catalog[TIED]

    response = post_tfidf(client, RECOMMENDATIONS_ROUTE, limit=2)
    assert response.status_code == 200
    data = response.json()
    assert [item["song"]["id"] for item in data["recommendations"]] == [TIED, JAZZ_MATCH]
    assert data["seedResults"][0]["recommendationIds"] == [TIED, JAZZ_MATCH]
    assert {
        node["id"] for node in data["graph"]["nodes"] if node["type"] == "song"
    } == {f"song:{TIED}", f"song:{JAZZ_MATCH}"}


def test_tfidf_strategy_distinguishes_seed_displaced_by_limit_from_no_candidates(client, model_version, catalog):
    seeds = [ROCK_SEED, JAZZ_MATCH]
    unlimited = post_tfidf(client, RECOMMENDATIONS_ROUTE, seeds=seeds)
    assert unlimited.status_code == 200
    assert unlimited.json()["seedResults"][1]["recommendationIds"]

    limited = post_tfidf(client, RECOMMENDATIONS_ROUTE, seeds=seeds, limit=1)
    assert limited.status_code == 200
    data = limited.json()
    assert [item["song"]["id"] for item in data["recommendations"]] == [ROCK_MATCH]
    rock, jazz = data["seedResults"]
    assert rock["seedId"] == ROCK_SEED
    assert rock["status"] == "recommended"
    assert rock["recommendationIds"] == [ROCK_MATCH]
    assert jazz["seedId"] == JAZZ_MATCH
    assert jazz["status"] == "limit"
    assert jazz["recommendationIds"] == []
    assert jazz["searchLimited"] is False
    assert f"song:{ROCK_MATCH}" not in reachable_from(data["graph"], f"seed:{JAZZ_MATCH}")


def test_tfidf_search_limit_only_marks_seed_with_uninspected_candidates(client, model_dir, catalog, monkeypatch):
    rock_candidates = [uid(i) for i in range(1000, 1032)]
    jazz_candidate, jazz_artist = uid(20), uid(200)
    records = [
        (ROCK_SEED, ["rock"]),
        (JAZZ_MATCH, ["jazz"]),
        (jazz_candidate, ["jazz"]),
        *((mbid, ["rock"]) for mbid in rock_candidates),
    ]
    build_from_records(records, model_dir, dataset_version=DATASET)
    catalog[jazz_candidate] = (song_dict(jazz_candidate, "Jazz match", "Jazz artist"), {"jazz": 1}, jazz_artist)
    for mbid in rock_candidates:
        catalog[mbid] = (song_dict(mbid, "Rock match", "Rock artist"), {"rock": 1}, uid(201))
    profile = Mock(side_effect=catalog.__getitem__)
    monkeypatch.setattr(mb, "recording_profile", profile)

    response = post_tfidf(
        client, RECOMMENDATIONS_ROUTE, seeds=[ROCK_SEED, JAZZ_MATCH], limit=1, excludeArtists=[jazz_artist],
    )
    assert response.status_code == 200
    data = response.json()
    assert [item["song"]["id"] for item in data["recommendations"]] == [rock_candidates[0]]
    profile.assert_any_call(jazz_candidate)
    results = {result["seedId"]: result for result in data["seedResults"]}
    assert results[ROCK_SEED]["searchLimited"] is True
    assert results[JAZZ_MATCH]["searchLimited"] is False
    assert results[JAZZ_MATCH]["recommendationIds"] == []


@pytest.mark.parametrize(
    ("failed_call", "status", "code"),
    [
        ("seed_profile", 404, "RECOMMENDATION_SEEDS_NOT_FOUND"),
        ("seed_profile", 503, "TFIDF_SEED_UNAVAILABLE"),
        ("candidate_profile", 503, "TFIDF_CATALOG_UNAVAILABLE"),
        ("recording_check", 503, "TFIDF_CATALOG_UNAVAILABLE"),
    ],
)
def test_tfidf_strategy_reports_catalog_failures(client, model_version, catalog, monkeypatch, failed_call, status, code):
    def unavailable():
        raise mb.MusicBrainzError("private catalog diagnostic", status)

    def recording_profile(mbid):
        if failed_call == "seed_profile" and mbid == ROCK_JAZZ_SEED:
            unavailable()
        if failed_call == "candidate_profile" and mbid != ROCK_JAZZ_SEED:
            unavailable()
        return catalog[mbid]

    monkeypatch.setattr(mb, "recording_profile", recording_profile)
    if failed_call == "recording_check":
        monkeypatch.setattr(mb, "recording_check", lambda _mbid: unavailable())

    response = post_tfidf(client, RECOMMENDATIONS_ROUTE, allowExplicit=False)
    assert response.status_code == status
    assert response.json()["code"] == code
    assert "private catalog diagnostic" not in response.text


@pytest.mark.parametrize("artist_id", [None, "invalid-uuid"], ids=["missing", "invalid"])
@pytest.mark.parametrize("exclusion", ["none", "artist", "version"])
def test_tfidf_strategy_rejects_candidate_without_valid_artist(client, model_version, catalog, artist_id, exclusion):
    song, tags, _ = catalog[TIED]
    catalog[TIED] = (song, tags, artist_id)
    excluded_song, _, excluded_artist = catalog[EXCLUDED]
    exclusions = {
        "none": {},
        "artist": {"excludeArtists": [excluded_artist]},
        "version": {"excludeVersions": [{"artistId": excluded_artist, "title": excluded_song["title"]}]},
    }

    response = post_tfidf(client, RECOMMENDATIONS_ROUTE, **exclusions[exclusion])
    assert response.status_code == 503
    data = response.json()
    assert data["code"] == "TFIDF_CATALOG_UNAVAILABLE"
    assert {"recommendations", "graph", "seedResults"}.isdisjoint(data)


@pytest.mark.parametrize("preferences", [{"discoveryMode": "adventurous"}, {"preferredTags": ["rock"]}])
def test_tfidf_strategy_rejects_incompatible_preferences_before_loading_model(client, preferences):
    response = post_tfidf(client, RECOMMENDATIONS_ROUTE, **preferences)
    assert response.status_code == 422
    assert response.json()["code"] == "TFIDF_UNSUPPORTED_PREFERENCES"


def test_omitting_strategy_retains_hybrid_recommendations_without_a_tag_model(client, catalog, monkeypatch):
    song, _, artist_id = catalog[BEST]
    monkeypatch.setattr(mb, "artists_by_tags", lambda _tags: [(artist_dict(artist_id, song["artist"]), {"rock": 1})])
    monkeypatch.setattr(mb, "album_tracks", lambda _artist: [song])

    response = client.post(RECOMMENDATIONS_ROUTE, json={"seeds": [ROCK_JAZZ_SEED], "limit": 1})
    assert response.status_code == 200
    data = response.json()
    [item] = data["recommendations"]
    assert item["song"]["id"] == BEST
    assert item["artistId"] == artist_id
    assert data["seedResults"][0]["recommendationIds"] == [BEST]
    assert f"song:{BEST}" in reachable_from(data["graph"], f"seed:{ROCK_JAZZ_SEED}")


@pytest.mark.parametrize("failed_operation", ["recording_profile", "artists_by_tags"])
def test_hybrid_reports_catalog_unavailable_when_all_seeds_fail(client, catalog, monkeypatch, failed_operation):
    def unavailable(_):
        raise mb.MusicBrainzError("private upstream diagnostic", 503)

    monkeypatch.setattr(mb, failed_operation, unavailable)
    response = client.post(RECOMMENDATIONS_ROUTE, json={"seeds": [ROCK_JAZZ_SEED, ROCK_SEED], "limit": 2})
    assert response.status_code == 503
    data = response.json()
    assert data["code"] == "RECOMMENDATION_CATALOG_UNAVAILABLE"
    assert {"recommendations", "graph", "seedResults"}.isdisjoint(data)
    assert "private upstream diagnostic" not in response.text


def test_hybrid_reports_not_found_when_all_seeds_are_missing(client, monkeypatch):
    profile = Mock(side_effect=mb.MusicBrainzError("Recording not found", 404))
    monkeypatch.setattr(mb, "recording_profile", profile)
    seeds = [ROCK_JAZZ_SEED, ROCK_SEED]
    response = client.post(RECOMMENDATIONS_ROUTE, json={"strategy": "hybrid", "seeds": seeds})
    assert response.status_code == 404
    data = response.json()
    assert data["code"] == "RECOMMENDATION_SEEDS_NOT_FOUND"
    assert {"recommendations", "graph", "seedResults"}.isdisjoint(data)
    assert [call.args[0] for call in profile.call_args_list] == seeds


@pytest.mark.parametrize("strategy", ["hybrid", "tfidf_cosine"])
def test_recommendations_distinguish_missing_and_unavailable_seeds_in_partial_success(
    client, model_version, catalog, monkeypatch, strategy,
):
    song, _, artist_id = catalog[BEST]

    def profile(mbid):
        if mbid == UNKNOWN:
            raise mb.MusicBrainzError("Recording not found", 404)
        if mbid == ROCK_SEED:
            raise mb.MusicBrainzError("Catalog unavailable", 503)
        return catalog[mbid]

    monkeypatch.setattr(mb, "recording_profile", profile)
    monkeypatch.setattr(mb, "artists_by_tags", lambda _: [(artist_dict(artist_id, song["artist"]), {"rock": 1})])
    monkeypatch.setattr(mb, "album_tracks", lambda _: [song])
    response = client.post(
        RECOMMENDATIONS_ROUTE,
        json={
            "strategy": strategy, "seeds": [UNKNOWN, ROCK_SEED, ROCK_JAZZ_SEED],
            "limit": 1, "excludeRecordings": [EXCLUDED],
        },
    )
    assert response.status_code == 200
    data = response.json()
    [item] = data["recommendations"]
    assert item["song"]["id"] == BEST
    assert item["seedIds"] == [ROCK_JAZZ_SEED]
    missing, failed, healthy = data["seedResults"]
    assert (missing["seedId"], missing["status"], missing["recommendationIds"]) == (UNKNOWN, "not_found", [])
    assert (failed["seedId"], failed["status"], failed["recommendationIds"]) == (ROCK_SEED, "unavailable", [])
    assert (healthy["seedId"], healthy["status"], healthy["recommendationIds"]) == (
        ROCK_JAZZ_SEED, "recommended", [BEST],
    )
    for mbid in (UNKNOWN, ROCK_SEED):
        assert reachable_from(data["graph"], f"seed:{mbid}") == {f"seed:{mbid}", f"status:{mbid}"}
    assert f"song:{BEST}" in reachable_from(data["graph"], f"seed:{ROCK_JAZZ_SEED}")


@pytest.mark.parametrize(
    ("strategy", "code"),
    [("hybrid", "RECOMMENDATION_CATALOG_UNAVAILABLE"), ("tfidf_cosine", "TFIDF_SEED_UNAVAILABLE")],
)
def test_recommendations_report_unavailable_for_missing_and_failed_seeds_without_results(
    client, model_version, monkeypatch, strategy, code,
):
    def profile(mbid):
        if mbid == UNKNOWN:
            raise mb.MusicBrainzError("Recording not found", 404)
        raise mb.MusicBrainzError("Catalog unavailable", 503)

    monkeypatch.setattr(mb, "recording_profile", profile)
    response = client.post(RECOMMENDATIONS_ROUTE, json={"strategy": strategy, "seeds": [UNKNOWN, ROCK_SEED]})
    assert response.status_code == 503
    data = response.json()
    assert data["code"] == code
    assert {"recommendations", "graph", "seedResults"}.isdisjoint(data)


@pytest.mark.parametrize("reject_alias", [True, False], ids=["reject-alias", "reject-canonical"])
def test_hybrid_rejects_alias_and_canonical_recording_in_both_directions(client, catalog, monkeypatch, reject_alias):
    alias, canonical = uid(80), uid(81)
    rejected, candidate = (alias, canonical) if reject_alias else (canonical, alias)
    fresh_song, _, artist_id = catalog[BEST]
    resolver = Mock(side_effect=lambda ids: {mbid: canonical if mbid == alias else mbid for mbid in ids})
    monkeypatch.setattr(mb, "resolve_recording_ids", resolver)
    monkeypatch.setattr(mb, "artists_by_tags", lambda _: [(artist_dict(artist_id, fresh_song["artist"]), {"rock": 1})])
    blocked_song = song_dict(candidate, "Rejected song", fresh_song["artist"])
    if reject_alias:
        monkeypatch.setattr(mb, "album_tracks", lambda _: [blocked_song, fresh_song])
    else:
        monkeypatch.setattr(mb, "similar_songs", lambda _: ((blocked_song, 0.9, artist_id),))
        monkeypatch.setattr(mb, "album_tracks", lambda _: [fresh_song])

    response = client.post(RECOMMENDATIONS_ROUTE, json={"seeds": [ROCK_JAZZ_SEED], "rejectedRecordingIds": [rejected]})
    assert response.status_code == 200
    data = response.json()
    resolver.assert_any_call({rejected})
    if not reject_alias:
        resolver.assert_any_call({alias})
    assert [item["song"]["id"] for item in data["recommendations"]] == [BEST]
    assert data["seedResults"][0]["recommendationIds"] == [BEST]


def test_hybrid_never_recommends_nonofficial_lastfm_alias_after_canonicalizing(client, catalog, monkeypatch):
    alias, canonical = uid(80), uid(81)
    fresh_song, _, artist_id = catalog[BEST]
    hint = song_dict(alias, "Unofficial recording", fresh_song["artist"])
    resolver = Mock(side_effect=lambda ids: {mbid: canonical if mbid == alias else mbid for mbid in ids})
    check = Mock(return_value=(False, False))
    monkeypatch.setattr(mb, "resolve_recording_ids", resolver)
    monkeypatch.setattr(mb, "recording_check", check)
    monkeypatch.setattr(mb, "artists_by_tags", lambda _: [(artist_dict(artist_id, fresh_song["artist"]), {"rock": 1})])
    monkeypatch.setattr(mb, "similar_songs", lambda _: ((hint, 0.9, artist_id),))
    monkeypatch.setattr(mb, "album_tracks", lambda _: [fresh_song])

    response = client.post(
        RECOMMENDATIONS_ROUTE, json={"seeds": [ROCK_JAZZ_SEED], "limit": 2, "rejectedRecordingIds": [EXCLUDED]},
    )
    assert response.status_code == 200
    data = response.json()
    resolver.assert_any_call({alias})
    check.assert_called_once_with(canonical)
    assert hint["id"] == alias
    assert [item["song"]["id"] for item in data["recommendations"]] == [BEST]
    assert data["seedResults"][0]["recommendationIds"] == [BEST]


def test_hybrid_keeps_official_album_recording_when_same_id_lastfm_lookup_fails(client, catalog, monkeypatch):
    album_song, _, artist_id = catalog[BEST]
    hint = {**album_song, "title": "Unverified Last.fm suggestion"}
    resolver = Mock(side_effect=mb.MusicBrainzError("Catalog timeout", 503))
    monkeypatch.setattr(mb, "resolve_recording_ids", resolver)
    monkeypatch.setattr(mb, "artists_by_tags", lambda _: [(artist_dict(artist_id, album_song["artist"]), {"rock": 1})])
    monkeypatch.setattr(mb, "similar_songs", lambda _: ((hint, 0.9, artist_id),))
    monkeypatch.setattr(mb, "album_tracks", lambda _: [album_song])

    response = client.post(RECOMMENDATIONS_ROUTE, json={"seeds": [ROCK_JAZZ_SEED], "limit": 1})
    assert response.status_code == 200
    data = response.json()
    [recommendation] = data["recommendations"]
    assert recommendation["song"] == album_song
    assert data["seedResults"][0]["searchLimited"] is True
    resolver.assert_called_once_with({BEST})


@pytest.mark.parametrize("shared_mbid", [False, True], ids=["distinct-album-mbid", "shared-mbid"])
def test_hybrid_public_fallback_skips_fifth_lastfm_candidate_and_backfills_album(
    client, catalog, monkeypatch, shared_mbid,
):
    artist_ids = [uid(i) for i in range(200, 205)]
    hints = []
    albums = {}
    for index, artist_id in enumerate(artist_ids):
        artist_name = f"Artist {index}"
        hint_id = uid(1000 + index)
        hints.append((song_dict(hint_id, f"Similar {index}", artist_name), 0.9, artist_id))
        album_id = hint_id if shared_mbid else uid(1100 + index)
        albums[artist_id] = song_dict(album_id, f"Album {index}", artist_name)
    artists = [(artist_dict(artist_id, albums[artist_id]["artist"]), {"rock": 1}) for artist_id in artist_ids]
    monkeypatch.setattr(mb, "active_source", lambda: "public_api")
    monkeypatch.setattr(mb, "artists_by_tags", lambda _: artists)
    monkeypatch.setattr(mb, "similar_songs", lambda _: tuple(hints))
    monkeypatch.setattr(mb, "album_tracks", lambda artist_id: [albums[artist_id]])
    resolver = Mock(wraps=mb.resolve_recording_ids)
    monkeypatch.setattr(mb, "resolve_recording_ids", resolver)

    response = client.post(
        RECOMMENDATIONS_ROUTE, json={"seeds": [ROCK_JAZZ_SEED], "limit": 5, "rejectedRecordingIds": [EXCLUDED]},
    )
    assert response.status_code == 200
    data = response.json()
    resolved_ids = set().union(*(call.args[0] for call in resolver.call_args_list))
    resolved_hints = {hint["id"] for hint, _, _ in hints if hint["id"] in resolved_ids}
    assert len(resolved_hints) == 4
    assert resolved_ids == resolved_hints | {EXCLUDED}
    [dropped_artist] = [aid for hint, _, aid in hints if hint["id"] not in resolved_hints]
    backfill = albums[dropped_artist]
    expected_ids = resolved_hints | {backfill["id"]}
    recs = {item["song"]["id"]: item for item in data["recommendations"]}
    assert set(recs) == expected_ids
    assert recs[backfill["id"]]["song"]["title"] == backfill["title"]
    [result] = data["seedResults"]
    assert result["searchLimited"] is True
    assert set(result["recommendationIds"]) == expected_ids


def test_hybrid_public_fallback_requires_local_catalog_above_exclusion_limit(client, public_catalog):
    rejected = [uid(i) for i in range(1000, 1005)]
    response = client.post(RECOMMENDATIONS_ROUTE, json={"seeds": [ROCK_JAZZ_SEED], "rejectedRecordingIds": rejected})
    assert response.status_code == 503
    data = response.json()
    assert data["code"] == "RECOMMENDATION_LOCAL_CATALOG_REQUIRED"
    assert "catálogo local" in data["detail"]
    assert {"recommendations", "graph", "seedResults"}.isdisjoint(data)
    public_catalog.assert_not_called()


@pytest.mark.parametrize("resolver_failure", ["incomplete", "unavailable"])
def test_hybrid_fails_closed_when_rejection_identities_cannot_be_resolved(client, catalog, monkeypatch, resolver_failure):
    rejected = [uid(80), uid(81)]
    if resolver_failure == "incomplete":
        resolver = Mock(return_value={rejected[0]: rejected[0]})
    else:
        resolver = Mock(side_effect=mb.MusicBrainzError("Catalog unavailable", 503))
    monkeypatch.setattr(mb, "resolve_recording_ids", resolver)

    response = client.post(RECOMMENDATIONS_ROUTE, json={"seeds": [ROCK_JAZZ_SEED], "rejectedRecordingIds": rejected})
    assert response.status_code == 503
    data = response.json()
    assert data["code"] == "RECOMMENDATION_CATALOG_UNAVAILABLE"
    assert {"recommendations", "graph", "seedResults"}.isdisjoint(data)
    resolver.assert_called_once_with(set(rejected))
