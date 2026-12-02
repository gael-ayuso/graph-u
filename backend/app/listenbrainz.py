"""Public, bounded ListenBrainz Labs session-based candidate provider."""

from __future__ import annotations

import json
import math
import threading
import time
from collections import OrderedDict
from uuid import UUID

import httpx

from .config import DEFAULT_USER_AGENT, read_env

URL = "https://labs.api.listenbrainz.org/similar-recordings/json"
ALGORITHM = "session_based_days_7500_session_300_contribution_5_threshold_15_limit_50_skip_30_top_n_listeners_1000"
MAX_SEEDS = 20
MAX_CANDIDATES_PER_SEED = 100
MAX_RESPONSE_BYTES = 2_000_000
CACHE_TTL_SECONDS = 3600.0
CACHE_MAX_SEEDS = 512
ERROR_COOLDOWN_SECONDS = 5.0
REQUEST_DEADLINE_SECONDS = 8.0

_client = httpx.Client(
    headers={
        "User-Agent": read_env("MUSICBRAINZ_USER_AGENT").strip() or DEFAULT_USER_AGENT
    },
    timeout=httpx.Timeout(3.0, connect=3.0),
    follow_redirects=False,
    trust_env=False,
)
_lock = threading.Lock()
_request_lock = threading.Lock()
_cache: OrderedDict[str, tuple[float, dict[str, float]]] = OrderedDict()
_unavailable_until = 0.0


class ListenBrainzError(Exception):
    """The remote provider is unavailable or returned an invalid response."""


def _uuid(value: object) -> str:
    if not isinstance(value, str) or len(value) != 36:
        raise ValueError("Expected a hyphenated UUID")
    try:
        result = str(UUID(value))
    except ValueError as exc:
        raise ValueError("Expected a hyphenated UUID") from exc
    if result != value.lower():
        raise ValueError("Expected a hyphenated UUID")
    return result


def _fetch(seeds: list[str]) -> dict[str, dict[str, float]]:
    deadline = time.monotonic() + REQUEST_DEADLINE_SECONDS
    params = [("algorithm", ALGORITHM), *(("recording_mbids", seed) for seed in seeds)]
    try:
        with _client.stream("GET", URL, params=params) as response:
            response.raise_for_status()
            data = bytearray()
            for chunk in response.iter_bytes():
                if (
                    time.monotonic() > deadline
                    or len(data) + len(chunk) > MAX_RESPONSE_BYTES
                ):
                    raise ListenBrainzError("ListenBrainz response exceeded its limits")
                data.extend(chunk)
        if time.monotonic() > deadline:
            raise ListenBrainzError("ListenBrainz request timed out")
        rows = json.loads(
            data, parse_constant=lambda _: (_ for _ in ()).throw(ValueError())
        )
    except (httpx.HTTPError, ValueError, RecursionError) as exc:
        raise ListenBrainzError(
            "ListenBrainz is unavailable or returned invalid JSON"
        ) from exc

    if not isinstance(rows, list):
        raise ListenBrainzError("ListenBrainz returned an invalid response")
    result: dict[str, dict[str, float]] = {seed: {} for seed in seeds}
    valid_rows = 0
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            reference = _uuid(row.get("reference_mbid"))
            candidate = _uuid(row.get("recording_mbid"))
            raw_score = row.get("score")
            if isinstance(raw_score, bool) or not isinstance(raw_score, (int, float)):
                continue
            score = float(raw_score)
        except (ValueError, OverflowError):
            continue
        if reference not in result or not math.isfinite(score) or score < 0:
            continue
        valid_rows += 1
        candidates = result[reference]
        candidates[candidate] = max(score, candidates.get(candidate, score))
    if rows and not valid_rows:
        raise ListenBrainzError("ListenBrainz returned no valid rows")
    return {
        seed: dict(
            sorted(candidates.items(), key=lambda item: (-item[1], item[0]))[
                :MAX_CANDIDATES_PER_SEED
            ]
        )
        for seed, candidates in result.items()
    }


def similar_recordings(seeds: list[str]) -> dict[str, dict[str, float]]:
    """Return canonical seed -> candidate -> raw score; raise ValueError for bad input.

    Only public recording MBIDs are sent to Labs. Empty results are cached just as
    successful results are. Provider failures raise ListenBrainzError, not empty data.
    """
    global _unavailable_until
    if not isinstance(seeds, list) or len(seeds) > MAX_SEEDS:
        raise ValueError("Expected a list of at most 20 recording UUIDs")
    canonical = list(dict.fromkeys(_uuid(seed) for seed in seeds))
    if not canonical:
        return {}

    # Never queue an unbounded number of callers behind a slow upstream request.
    if not _request_lock.acquire(timeout=0.1):
        raise ListenBrainzError("ListenBrainz request is already in progress")
    try:
        now = time.monotonic()
        with _lock:
            found: dict[str, dict[str, float]] = {}
            missing = []
            for seed in canonical:
                item = _cache.get(seed)
                if item is not None and item[0] > now:
                    _cache.move_to_end(seed)
                    found[seed] = dict(item[1])
                else:
                    _cache.pop(seed, None)
                    missing.append(seed)
            if missing and now < _unavailable_until:
                raise ListenBrainzError("ListenBrainz is temporarily unavailable")
        if missing:
            try:
                fresh = _fetch(missing)
            except ListenBrainzError:
                with _lock:
                    _unavailable_until = time.monotonic() + ERROR_COOLDOWN_SECONDS
                raise
            with _lock:
                expires = time.monotonic() + CACHE_TTL_SECONDS
                for seed in missing:
                    _cache[seed] = (expires, dict(fresh[seed]))
                    _cache.move_to_end(seed)
                while len(_cache) > CACHE_MAX_SEEDS:
                    _cache.popitem(last=False)
            found.update(fresh)
        return {seed: dict(found[seed]) for seed in canonical}
    finally:
        _request_lock.release()
