"""Tests for the public session-based Labs provider."""
import json
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import listenbrainz as lb

A = "8a49dba0-253a-4535-b87f-78bb035336ce"
B = "faea2aa0-80a9-41be-9b1e-3b994f4f76ac"
C = "f3bba4cd-8018-468b-902e-bc8f029593e5"
D = "0e6871fc-d16f-4cc8-86fc-c8d368f906d4"


@pytest.fixture(autouse=True)
def reset():
    with lb._lock:
        lb._cache.clear()
        lb._unavailable_until = 0
    yield
    with lb._lock:
        lb._cache.clear()
        lb._unavailable_until = 0


def transport(monkeypatch, handler):
    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)
    monkeypatch.setattr(lb, "_client", client)
    return client


def row(ref=A, candidate=C, score=1):
    return {"reference_mbid": ref, "recording_mbid": candidate, "score": score}


def test_batch_canonical_order_dedup_and_cache_isolation(monkeypatch):
    calls = []
    def handler(request):
        calls.append(request)
        return httpx.Response(200, json=[row(A.upper(), C.upper(), 3), row(A, D, 7), row(A, C, 9), row(B, C, 2), row(A, D, 7)])
    transport(monkeypatch, handler)
    result = lb.similar_recordings([A.upper(), B, A])
    assert result == {A: {C: 9.0, D: 7.0}, B: {C: 2.0}}
    assert list(result[A]) == [C, D]
    assert str(calls[0].url).startswith(lb.URL + "?")
    assert calls[0].url.params.get_list("recording_mbids") == [A, B]
    assert set(calls[0].url.params.keys()) == {"algorithm", "recording_mbids"}
    assert calls[0].url.params["algorithm"] == lb.ALGORITHM
    result[A].clear()
    assert lb.similar_recordings([A])[A] == {C: 9.0, D: 7.0}
    assert len(calls) == 1


def test_empty_results_are_cached_and_include_each_seed(monkeypatch):
    calls = []
    transport(monkeypatch, lambda request: (calls.append(request), httpx.Response(200, json=[]))[1])
    assert lb.similar_recordings([A, B]) == {A: {}, B: {}}
    assert lb.similar_recordings([B]) == {B: {}}
    assert lb.similar_recordings([]) == {}
    assert len(calls) == 1


@pytest.mark.parametrize("seeds", [None, "bad", ["bad"], [None], [A] * (lb.MAX_SEEDS + 1), [A, "urn:uuid:" + B]])
def test_rejects_bad_inputs_before_network(monkeypatch, seeds):
    transport(monkeypatch, lambda _: pytest.fail("unexpected network request"))
    with pytest.raises(ValueError):
        lb.similar_recordings(seeds)


@pytest.mark.parametrize("mode", ["timeout", "429"])
def test_remote_failures_are_not_empty_and_are_throttled(monkeypatch, mode):
    calls = []
    def handler(request):
        calls.append(request)
        if mode == "timeout":
            raise httpx.ReadTimeout("timeout", request=request)
        return httpx.Response(429)
    transport(monkeypatch, handler)
    for _ in range(2):
        with pytest.raises(lb.ListenBrainzError):
            lb.similar_recordings([A])
    assert len(calls) == 1
    lb._unavailable_until = 0
    with pytest.raises(lb.ListenBrainzError):
        lb.similar_recordings([A])
    assert len(calls) == 2


def test_invalid_rows_are_ignored_and_ties_sort_by_uuid(monkeypatch):
    rows = [row(A, C, 4), row(A, D, 4), row(B, C, -1), row(A, C, True), row(A, "bad", 10), row("bad", C, 1), row(A, C, float("inf"))]
    transport(monkeypatch, lambda _: httpx.Response(200, content=json.dumps(rows)))
    # JSON Infinity is itself invalid, so use a separate valid JSON payload.
    rows.pop()
    assert list(lb.similar_recordings([A, B])[A]) == [D, C]
    assert lb.similar_recordings([B]) == {B: {}}


@pytest.mark.parametrize("body", ['{}', '[{}]', '[{"score": NaN}]', 'invalid'])
def test_global_invalid_response_raises(monkeypatch, body):
    transport(monkeypatch, lambda _: httpx.Response(200, text=body))
    with pytest.raises(lb.ListenBrainzError):
        lb.similar_recordings([A])


def test_payload_and_candidate_limits(monkeypatch):
    rows = [row(A, f"00000000-0000-0000-0000-{i:012x}", i) for i in range(125)]
    transport(monkeypatch, lambda _: httpx.Response(200, json=rows))
    candidates = lb.similar_recordings([A])[A]
    assert len(candidates) == lb.MAX_CANDIDATES_PER_SEED
    assert next(iter(candidates.values())) == 124
    lb._cache.clear()
    monkeypatch.setattr(lb, "MAX_RESPONSE_BYTES", 10)
    with pytest.raises(lb.ListenBrainzError):
        lb.similar_recordings([A])
