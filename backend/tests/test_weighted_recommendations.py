"""Unit tests for Stage 3 weighted hybrid normalization, blending, and diversification."""

import json
import math

import pytest
from conftest import song_dict, uid

from app.weighted_recommendations import (
    DEFAULT_WEIGHTS,
    DIVERSIFICATION,
    POLICY,
    SIGNALS,
    Channel,
    blend_ranked,
    configure_weights,
    dataset_hash,
)


def _candidate(
    mbid: str,
    title: str,
    artist_id: str,
    artist_name: str,
    score: float,
    reasons: list[dict],
) -> dict:
    return {
        "song": song_dict(mbid, title, artist_name),
        "artistId": artist_id,
        "score": score,
        "reasons": reasons,
    }


def _channels(
    *,
    tags: Channel | None = None,
    graph: Channel | None = None,
    listens: Channel | None = None,
) -> dict[str, Channel]:
    return {
        "tags": tags or Channel("empty"),
        "graph": graph or Channel("empty"),
        "listens": listens or Channel("empty"),
    }


def test_configure_weights_accepts_blank_default_and_valid_json():
    assert configure_weights("") == DEFAULT_WEIGHTS
    assert configure_weights("   \n ") == DEFAULT_WEIGHTS
    configured = configure_weights('{"tags": 0.5, "graph": 0.3, "listens": 0.2}')
    assert configured == {"tags": 0.5, "graph": 0.3, "listens": 0.2}
    assert list(configured) == list(SIGNALS)
    zeroed = configure_weights('{"tags": 1, "graph": 0, "listens": 0}')
    assert zeroed == {"tags": 1.0, "graph": 0.0, "listens": 0.0}


@pytest.mark.parametrize(
    "raw",
    [
        "{not-json",
        "[]",
        '{"tags": 0.5, "graph": 0.5}',
        '{"tags": 0.4, "graph": 0.3, "listens": 0.2, "extra": 0.1}',
        '{"tags": true, "graph": 0.0, "listens": 0.0}',
        '{"tags": "0.5", "graph": 0.25, "listens": 0.25}',
        '{"tags": -0.1, "graph": 0.6, "listens": 0.5}',
        '{"tags": 1.1, "graph": 0.0, "listens": 0.0}',
        '{"tags": 0.4, "graph": 0.4, "listens": 0.3}',
        '{"tags": 0.2, "graph": 0.2, "listens": 0.2}',
    ],
)
def test_configure_weights_rejects_invalid_configurations(raw):
    with pytest.raises(ValueError):
        configure_weights(raw)


def test_configure_weights_rejects_non_finite_floats():
    with pytest.raises(ValueError):
        configure_weights(json.dumps({"tags": 0.5, "graph": 0.5, "listens": 0.0}).replace("0.5", "NaN", 1))


def test_blend_ranked_unions_unique_candidates_normalizes_by_max_and_accumulates_seed_reasons():
    seed_a, seed_b = uid(1), uid(2)
    rec_all, rec_tg, rec_l_only = uid(10), uid(11), uid(12)
    artist_1, artist_2, artist_3 = uid(20), uid(21), uid(22)

    channels = _channels(
        tags=Channel(
            status="available",
            model_version="tfidf-v1",
            dataset_version="tags-ds-1",
            candidates={
                rec_all: _candidate(
                    rec_all,
                    "All Signals",
                    artist_1,
                    "Artist 1",
                    0.4,
                    [{"seedId": seed_a, "sharedTags": ["indie", "rock"]}],
                ),
                rec_tg: _candidate(
                    rec_tg,
                    "Tags And Graph",
                    artist_2,
                    "Artist 2",
                    0.8,
                    [
                        {"seedId": seed_a, "sharedTags": ["rock"]},
                        {"seedId": seed_b, "sharedTags": ["shoegaze", "rock"]},
                    ],
                ),
            },
        ),
        graph=Channel(
            status="available",
            model_version="graph-v1",
            dataset_version="graph-ds-1",
            candidates={
                rec_all: _candidate(
                    rec_all,
                    "All Signals",
                    artist_1,
                    "Artist 1",
                    0.05,
                    [{"seedId": seed_b}],
                ),
                rec_tg: _candidate(
                    rec_tg,
                    "Tags And Graph",
                    artist_2,
                    "Artist 2",
                    0.025,
                    [{"seedId": seed_a}],
                ),
            },
        ),
        listens=Channel(
            status="available",
            model_version="lb-v1",
            dataset_version="lb-ds-1",
            candidates={
                rec_all: _candidate(
                    rec_all,
                    "All Signals",
                    artist_1,
                    "Artist 1",
                    60.0,
                    [{"seedId": seed_a}, {"seedId": seed_b}],
                ),
                rec_l_only: _candidate(
                    rec_l_only,
                    "Listens Only",
                    artist_3,
                    "Artist 3",
                    120.0,
                    [{"seedId": seed_b}],
                ),
            },
        ),
    )
    weights = {"tags": 0.5, "graph": 0.3, "listens": 0.2}

    blend, version, ranked = blend_ranked(channels, weights, [seed_b, seed_a])

    assert blend == {
        "policy": POLICY,
        "weights": weights,
        "effectiveWeights": weights,
        "signals": {
            "tags": {"status": "available", "modelVersion": "tfidf-v1", "datasetVersion": "tags-ds-1"},
            "graph": {"status": "available", "modelVersion": "graph-v1", "datasetVersion": "graph-ds-1"},
            "listens": {"status": "available", "modelVersion": "lb-v1", "datasetVersion": "lb-ds-1"},
        },
        "diversification": DIVERSIFICATION,
    }
    assert version.startswith("weighted-sha256:")
    # rec_all and rec_tg tie at 0.65; rec_all (uid 10) precedes rec_tg (uid 11) by ascending song.id
    assert [item["song"]["id"] for item in ranked] == [rec_all, rec_tg, rec_l_only]

    by_id = {item["song"]["id"]: item for item in ranked}

    # rec_tg: tags 0.8/0.8=1.0 -> 0.5; graph 0.025/0.05=0.5 -> 0.15; listens absent -> 0.0
    assert by_id[rec_tg]["score"] == pytest.approx(0.65)
    assert by_id[rec_tg]["signalScores"]["tags"] == {
        "rawScore": 0.8,
        "normalizedScore": 1.0,
        "contribution": pytest.approx(0.5),
    }
    assert by_id[rec_tg]["signalScores"]["graph"] == {
        "rawScore": 0.025,
        "normalizedScore": 0.5,
        "contribution": pytest.approx(0.15),
    }
    assert by_id[rec_tg]["signalScores"]["listens"] == {
        "rawScore": None,
        "normalizedScore": None,
        "contribution": 0.0,
    }
    # seedIds preserve caller seed_ids order [seed_b, seed_a]
    assert by_id[rec_tg]["seedIds"] == [seed_b, seed_a]
    reasons_tg = {r["seedId"]: r for r in by_id[rec_tg]["reasons"]}
    assert reasons_tg[seed_b] == {
        "seedId": seed_b,
        "score": pytest.approx(0.5),
        "sharedTags": ["shoegaze", "rock"],
        "signals": [],
    }
    assert reasons_tg[seed_a] == {
        "seedId": seed_a,
        "score": pytest.approx(0.65),
        "sharedTags": ["rock"],
        "signals": ["graph"],
    }
    assert by_id[rec_tg]["sharedTags"] == ["shoegaze", "rock"]
    assert by_id[rec_tg]["signals"] == ["graph"]

    # rec_all: tags 0.4/0.8=0.5 -> 0.25; graph 0.05/0.05=1.0 -> 0.3; listens 60/120=0.5 -> 0.1 => 0.65
    assert by_id[rec_all]["score"] == pytest.approx(0.65)
    reasons_all = {r["seedId"]: r for r in by_id[rec_all]["reasons"]}
    assert reasons_all[seed_a] == {
        "seedId": seed_a,
        "score": pytest.approx(0.25 + 0.1),
        "sharedTags": ["indie", "rock"],
        "signals": ["listens"],
    }
    assert reasons_all[seed_b] == {
        "seedId": seed_b,
        "score": pytest.approx(0.3 + 0.1),
        "sharedTags": [],
        "signals": ["graph", "listens"],
    }

    # rec_l_only: listens 120/120=1.0 -> 0.2; absent in tags & graph does not renormalize per candidate
    assert by_id[rec_l_only]["score"] == pytest.approx(0.2)
    assert by_id[rec_l_only]["signalScores"]["tags"]["normalizedScore"] is None
    assert by_id[rec_l_only]["signalScores"]["graph"]["normalizedScore"] is None


def test_blend_ranked_handles_non_zero_min_max_and_zero_candidate_vs_missing_signal():
    seed = uid(1)
    low, high, zero_cand = uid(10), uid(11), uid(12)
    a1, a2, a3 = uid(20), uid(21), uid(22)

    channels = _channels(
        tags=Channel(
            status="available",
            candidates={
                # Even with min=0.6 and max=0.9 (not starting at 0), normalization divides by max=0.9
                low: _candidate(low, "Low", a1, "Artist 1", 0.6, [{"seedId": seed, "sharedTags": ["jazz"]}]),
                high: _candidate(high, "High", a2, "Artist 2", 0.9, [{"seedId": seed, "sharedTags": ["jazz"]}]),
                zero_cand: _candidate(zero_cand, "Zero", a3, "Artist 3", 0.0, [{"seedId": seed, "sharedTags": []}]),
            },
        ),
        graph=Channel(
            status="available",
            candidates={
                # Graph is available at request level with max=10.0, but high is absent and zero_cand has score 0.0
                low: _candidate(low, "Low", a1, "Artist 1", 10.0, [{"seedId": seed}]),
                zero_cand: _candidate(zero_cand, "Zero", a3, "Artist 3", 0.0, [{"seedId": seed}]),
            },
        ),
        listens=Channel(status="empty"),
    )
    # Listens is empty -> effective weights renormalize tags:graph = 0.6:0.4 -> 0.6 and 0.4
    blend, _, ranked = blend_ranked(channels, {"tags": 0.6, "graph": 0.4, "listens": 0.0}, [seed])

    assert blend["effectiveWeights"] == {"tags": pytest.approx(0.6), "graph": pytest.approx(0.4), "listens": 0.0}
    by_id = {item["song"]["id"]: item for item in ranked}

    assert by_id[low]["signalScores"]["tags"]["normalizedScore"] == pytest.approx(0.6 / 0.9)
    assert by_id[low]["signalScores"]["graph"]["normalizedScore"] == pytest.approx(1.0)
    assert by_id[low]["score"] == pytest.approx(0.6 * (0.6 / 0.9) + 0.4)

    # Absent in an available channel stays rawScore=None / contribution=0.0; effectiveWeights stay fixed at request level
    assert by_id[high]["signalScores"]["graph"] == {"rawScore": None, "normalizedScore": None, "contribution": 0.0}
    assert by_id[high]["score"] == pytest.approx(0.6)

    # Present with rawScore=0.0 yields normalizedScore=0.0 (not None) and contribution=0.0
    assert by_id[zero_cand]["signalScores"]["tags"] == {
        "rawScore": 0.0,
        "normalizedScore": 0.0,
        "contribution": 0.0,
    }
    assert by_id[zero_cand]["signalScores"]["graph"] == {
        "rawScore": 0.0,
        "normalizedScore": 0.0,
        "contribution": 0.0,
    }
    assert by_id[zero_cand]["score"] == 0.0


def test_blend_ranked_per_seed_contribution_uses_seed_scores_for_listens_100_vs_0_and_two_tfidf_affinities():
    seed_a, seed_b = uid(1), uid(2)
    cand = uid(10)
    artist = uid(20)

    channels = _channels(
        tags=Channel(
            status="available",
            candidates={
                cand: _candidate(
                    cand,
                    "Dual Seed Song",
                    artist,
                    "Artist",
                    0.8,
                    [
                        {"seedId": seed_a, "score": 0.8, "sharedTags": ["rock", "indie"]},
                        {"seedId": seed_b, "score": 0.2, "sharedTags": ["rock"]},
                    ],
                )
            },
        ),
        graph=Channel(status="disabled"),
        listens=Channel(
            status="available",
            candidates={
                cand: _candidate(
                    cand,
                    "Dual Seed Song",
                    artist,
                    "Artist",
                    100.0,
                    [
                        {"seedId": seed_a, "score": 100.0},
                        {"seedId": seed_b, "score": 0.0},
                    ],
                )
            },
        ),
    )

    _, _, ranked = blend_ranked(channels, {"tags": 0.5, "graph": 0.0, "listens": 0.5}, [seed_a, seed_b])
    [item] = ranked
    assert item["score"] == pytest.approx(1.0)
    reasons = {r["seedId"]: r for r in item["reasons"]}
    assert reasons[seed_a]["score"] == pytest.approx(0.5 * (0.8 / 0.8) + 0.5 * (100.0 / 100.0))
    assert reasons[seed_b]["score"] == pytest.approx(0.5 * (0.2 / 0.8) + 0.5 * (0.0 / 100.0))


@pytest.mark.parametrize(
    ("graph_status", "listens_status"),
    [("empty", "empty"), ("unavailable", "empty"), ("unavailable", "disabled")],
)
def test_blend_ranked_renormalizes_effective_weights_when_sources_are_empty_unavailable_or_disabled(
    graph_status, listens_status
):
    seed = uid(1)
    cand = uid(10)
    channels = _channels(
        tags=Channel(
            status="available",
            candidates={cand: _candidate(cand, "Only Tags", uid(20), "Artist", 0.5, [{"seedId": seed, "sharedTags": ["pop"]}])},
        ),
        graph=Channel(status=graph_status),
        listens=Channel(status=listens_status),
    )

    blend, _, ranked = blend_ranked(channels, {"tags": 0.25, "graph": 0.5, "listens": 0.25}, [seed])

    assert blend["effectiveWeights"] == {"tags": pytest.approx(1.0), "graph": 0.0, "listens": 0.0}
    assert ranked[0]["score"] == pytest.approx(1.0)
    assert ranked[0]["signalScores"]["graph"] == {"rawScore": None, "normalizedScore": None, "contribution": 0.0}
    assert ranked[0]["signalScores"]["listens"] == {"rawScore": None, "normalizedScore": None, "contribution": 0.0}


def test_blend_ranked_handles_zero_max_channel_and_no_participating_channels():
    seed = uid(1)
    cand = uid(10)
    zero_only = _channels(
        tags=Channel(
            status="available",
            candidates={cand: _candidate(cand, "Zero Max", uid(20), "Artist", 0.0, [{"seedId": seed, "sharedTags": []}])},
        )
    )
    _, _, ranked = blend_ranked(zero_only, {"tags": 1.0, "graph": 0.0, "listens": 0.0}, [seed])
    assert ranked[0]["signalScores"]["tags"]["normalizedScore"] == 0.0
    assert ranked[0]["score"] == 0.0

    empty_blend, _, empty_ranked = blend_ranked(_channels(), DEFAULT_WEIGHTS.copy(), [seed])
    assert empty_blend["effectiveWeights"] == {"tags": 0.0, "graph": 0.0, "listens": 0.0}
    assert empty_ranked == []


def test_blend_ranked_tie_breaks_by_song_id_and_interleaves_artist_rounds_with_version_dedup():
    seed = uid(1)
    artist_a, artist_b = uid(30), uid(31)
    # Distinct artists with equal scores tie-break by ascending song id
    a_first = uid(10)
    a_second = uid(12)
    a_dup_version = uid(11)
    b_tied = uid(9)
    b_second = uid(15)

    channels = _channels(
        tags=Channel(
            status="available",
            candidates={
                a_first: _candidate(a_first, "Alpha", artist_a, "Artist A", 1.0, [{"seedId": seed, "sharedTags": ["rock"]}]),
                a_second: _candidate(a_second, "Gamma", artist_a, "Artist A", 0.9, [{"seedId": seed, "sharedTags": ["rock"]}]),
                # Same artist + title (case/whitespace variation), lower score than a_first -> deduplicated
                a_dup_version: _candidate(a_dup_version, " alpha ", artist_a, "Artist A", 0.5, [{"seedId": seed, "sharedTags": ["rock"]}]),
                b_tied: _candidate(b_tied, "Beta", artist_b, "Artist B", 1.0, [{"seedId": seed, "sharedTags": ["rock"]}]),
                b_second: _candidate(b_second, "Delta", artist_b, "Artist B", 0.4, [{"seedId": seed, "sharedTags": ["rock"]}]),
            },
        )
    )

    _, _, ranked = blend_ranked(channels, {"tags": 1.0, "graph": 0.0, "listens": 0.0}, [seed])

    # Round 0: b_tied (1.0, uid 9) before a_first (1.0, uid 10)
    # Round 1: a_second (0.9) before b_second (0.4); a_dup_version is deduplicated
    assert [item["song"]["id"] for item in ranked] == [b_tied, a_first, a_second, b_second]


def test_blend_ranked_dataset_version_changes_with_artist_or_normalized_title():
    seed = uid(1)
    cand_a, cand_b = uid(10), uid(11)
    artist_1, artist_2 = uid(20), uid(21)

    def make_channels(b_artist: str, b_title: str) -> dict[str, Channel]:
        return _channels(
            tags=Channel(
                status="available",
                model_version="tfidf-v1",
                dataset_version="tags-ds-1",
                candidates={
                    cand_a: _candidate(cand_a, "Alpha", artist_1, "Artist 1", 1.0, [{"seedId": seed, "sharedTags": ["rock"]}]),
                    cand_b: _candidate(cand_b, b_title, b_artist, "Artist B", 0.8, [{"seedId": seed, "sharedTags": ["rock"]}]),
                },
            )
        )

    weights = {"tags": 1.0, "graph": 0.0, "listens": 0.0}
    _, baseline_version, _ = blend_ranked(make_channels(artist_2, "Beta"), weights, [seed])
    _, same_normalized_title, _ = blend_ranked(make_channels(artist_2, " beta "), weights, [seed])
    _, changed_artist_version, _ = blend_ranked(make_channels(artist_1, "Beta"), weights, [seed])
    _, changed_title_version, _ = blend_ranked(make_channels(artist_2, "Alpha"), weights, [seed])

    assert baseline_version == same_normalized_title
    assert changed_artist_version != baseline_version
    assert changed_title_version != baseline_version


def test_dataset_hash_is_deterministic_and_sensitive_to_candidate_scores():
    first = dataset_hash({"a": 1, "b": [2, 3]}, "weighted")
    second = dataset_hash({"b": [2, 3], "a": 1}, "weighted")
    different = dataset_hash({"a": 1, "b": [2, 4]}, "weighted")

    assert first == second
    assert first.startswith("weighted-sha256:")
    assert first != different
    assert math.isfinite(sum(DEFAULT_WEIGHTS.values()))
