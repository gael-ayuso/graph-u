"""Rank the union of recordings returned by the Stage 3 signals."""

import hashlib
import json
import math
from collections import Counter
from dataclasses import dataclass, field
from typing import Literal

VERSION = "weighted-hybrid-v1"
SIGNALS = ("tags", "graph", "listens")
DEFAULT_WEIGHTS = dict.fromkeys(SIGNALS, 1 / len(SIGNALS))
POLICY = "request_available_max_v1"
DIVERSIFICATION = "artist_rounds_v1"

SignalStatus = Literal["available", "empty", "unavailable", "disabled"]


@dataclass
class Channel:
    status: SignalStatus
    candidates: dict[str, dict] = field(default_factory=dict)
    model_version: str | None = None
    dataset_version: str | None = None


def configure_weights(raw: str) -> dict[str, float]:
    if not raw.strip():
        return DEFAULT_WEIGHTS.copy()
    weights = json.loads(raw)
    if not isinstance(weights, dict) or set(weights) != set(SIGNALS):
        raise ValueError("Expected weights for tags, graph and listens")
    if any(
        type(weight) not in (int, float) or not 0 <= weight <= 1
        for weight in weights.values()
    ):
        raise ValueError("Weights must be finite numbers from 0 to 1")
    if not math.isclose(sum(weights.values()), 1, rel_tol=0, abs_tol=1e-9):
        raise ValueError("Weights must sum to 1")
    return {name: float(weights[name]) for name in SIGNALS}


def dataset_hash(value: object, namespace: str) -> str:
    body = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return f"{namespace}-sha256:{hashlib.sha256(body.encode()).hexdigest()}"


def _version_key(candidate: dict) -> tuple[str, str]:
    return candidate["artistId"], candidate["song"]["title"].strip().casefold()


def blend_ranked(
    channels: dict[str, Channel], weights: dict[str, float], seed_ids: list[str]
) -> tuple[dict, str, list[dict]]:
    """Normalize within each channel and apply effective weights once per request."""
    participating = [
        name
        for name in SIGNALS
        if channels[name].status == "available" and weights[name] > 0
    ]
    total_weight = sum(weights[name] for name in participating)
    effective = {
        name: weights[name] / total_weight if name in participating else 0.0
        for name in SIGNALS
    }
    pools = {
        name: channels[name].candidates if name in participating else {}
        for name in SIGNALS
    }
    maxima = {
        name: max((item["score"] for item in pool.values()), default=0.0)
        for name, pool in pools.items()
    }
    blend = {
        "policy": POLICY,
        "weights": weights,
        "effectiveWeights": effective,
        "signals": {
            name: {
                "status": channels[name].status,
                "modelVersion": channels[name].model_version,
                "datasetVersion": channels[name].dataset_version,
            }
            for name in SIGNALS
        },
        "diversification": DIVERSIFICATION,
    }
    dataset_version = dataset_hash(
        {
            "signals": blend["signals"],
            "candidates": {
                name: {
                    mbid: (item["score"], *_version_key(item))
                    for mbid, item in pool.items()
                }
                for name, pool in pools.items()
            },
        },
        "weighted",
    )

    ranked = []
    for mbid in sorted(set().union(*pools.values())):
        by_source = {name: pool[mbid] for name, pool in pools.items() if mbid in pool}
        primary = next(iter(by_source.values()))
        scores = {}
        per_seed: dict[str, dict] = {}

        for name in SIGNALS:
            candidate = by_source.get(name)
            raw = candidate["score"] if candidate is not None else None
            normalized = (
                None if raw is None else raw / maxima[name] if maxima[name] else 0.0
            )
            contribution = effective[name] * (normalized or 0.0)
            scores[name] = {
                "rawScore": raw,
                "normalizedScore": normalized,
                "contribution": contribution,
            }
            if candidate is None:
                continue
            for evidence in candidate["reasons"]:
                seed = evidence["seedId"]
                reason = per_seed.setdefault(
                    seed,
                    {"seedId": seed, "score": 0.0, "sharedTags": [], "signals": []},
                )
                if name == "graph":
                    # Personalized PageRank ranks a single joint distribution.
                    reason["score"] += contribution
                elif maxima[name]:
                    seed_score = evidence.get("score", raw)
                    reason["score"] += effective[name] * seed_score / maxima[name]
                if name == "tags":
                    reason["sharedTags"].extend(evidence["sharedTags"])
                else:
                    reason["signals"].append(name)

        reasons = [per_seed[seed] for seed in seed_ids if seed in per_seed]
        for reason in reasons:
            reason["sharedTags"] = list(dict.fromkeys(reason["sharedTags"]))
        score = sum(entry["contribution"] for entry in scores.values())
        ranked.append(
            {
                "song": primary["song"],
                "artistId": primary["artistId"],
                "score": min(score, 1.0),
                "signalScores": scores,
                "seedIds": [reason["seedId"] for reason in reasons],
                "reasons": reasons,
                "sharedTags": list(
                    dict.fromkeys(
                        tag for reason in reasons for tag in reason["sharedTags"]
                    )
                ),
                "signals": list(
                    dict.fromkeys(
                        signal for reason in reasons for signal in reason["signals"]
                    )
                ),
            }
        )

    # Keep relevance within each round while giving artists a turn before repeats.
    ranked.sort(key=lambda item: (-item["score"], item["song"]["id"]))
    occurrences: Counter[str] = Counter()
    versions = set()
    rounds = []
    for item in ranked:
        artist = item["artistId"]
        version = _version_key(item)
        if version in versions:
            continue
        versions.add(version)
        rounds.append((occurrences[artist], item))
        occurrences[artist] += 1
    rounds.sort(key=lambda entry: entry[0])
    return blend, dataset_version, [item for _, item in rounds]
