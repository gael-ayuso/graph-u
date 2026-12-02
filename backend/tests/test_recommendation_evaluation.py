import json

import pytest
from app.recommendation_evaluation import (
    load_cases,
    postgres_dsn,
    result_metrics,
    summarize,
    timings,
)

SEED = "00000000-0000-0000-0000-000000000001"
LIKED = "00000000-0000-0000-0000-000000000002"
REJECTED = "00000000-0000-0000-0000-000000000003"


def sample_response():
    return {
        "recommendations": [
            {"song": {"id": LIKED}, "artistId": "same-artist"},
            {"song": {"id": REJECTED}, "artistId": "same-artist"},
        ],
        "seedResults": [{"status": "recommended", "recommendationIds": [LIKED, REJECTED]}],
        "blend": {"signals": {"listens": {"status": "unavailable"}}},
    }


def test_precision_requires_a_fully_judged_top_k():
    case = {"seeds": [SEED], "relevant": [LIKED], "irrelevant": []}
    partial = result_metrics(sample_response(), case, 2)
    assert partial["judged"] == 1
    assert partial["judgment_coverage"] == 0.5
    assert partial["approval_among_judged"] == 1
    assert partial["precision_at_k"] is None
    assert partial["distinct_artist_ratio"] == 0.5
    assert partial["seed_coverage"] == 1

    fully_judged = {**case, "irrelevant": [REJECTED]}
    assert result_metrics(sample_response(), fully_judged, 2)["precision_at_k"] == 0.5
    assert result_metrics(sample_response(), fully_judged, 3)["precision_at_k"] is None


def test_comparison_counts_errors_and_unavailable_signals_separately():
    case = {"seeds": [SEED], "relevant": [], "irrelevant": []}
    samples = [
        {"variant": "equal", "seconds": 1, "ok": True, "metrics": result_metrics(sample_response(), case, 2)},
        {"variant": "equal", "seconds": 4, "ok": False, "code": "HTTP_503"},
    ]
    group = summarize(samples)["equal"]
    assert group["samples"] == 2
    assert group["successes"] == group["successful_under_target"] == 1
    assert group["p50_seconds"] == 2.5
    assert group["p95_seconds"] == 4
    assert group["errors"] == {"HTTP_503": 1}
    assert group["signal_states"] == {"listens": {"unavailable": 1}}
    assert group["precision_at_k"] is None
    assert timings([{"seconds": 3, "ok": True}], 3)["successful_under_target"] == 0


@pytest.mark.parametrize(
    "changes",
    [{"seeds": [SEED, SEED]}, {"relevant": [SEED]}, {"relevant": [LIKED], "irrelevant": [LIKED]}],
)
def test_manifest_rejects_ambiguous_inputs(tmp_path, changes):
    manifest = tmp_path / "cases.json"
    manifest.write_text(json.dumps({"cases": [{"id": "case", "seeds": [SEED], **changes}]}))
    with pytest.raises(ValueError, match="^(Cada caso|Los juicios)"):
        load_cases(manifest)


def test_postgres_dsn_keeps_connection_options_except_prisma_schema():
    assert postgres_dsn("postgresql://localhost/graphu?schema=app&sslmode=require") == (
        "postgresql://localhost/graphu?sslmode=require"
    )
