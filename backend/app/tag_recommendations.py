"""Recording-tag strategy; independent of the existing hybrid recommender."""
from __future__ import annotations

import sqlite3
from threading import Lock
from typing import Literal, Protocol
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field

from .auth import ServiceAPIError, verify_internal_auth
from .config import read_env
from .tag_model import TagModelError, load_tag_model

router = APIRouter()
_lock = Lock()
_models = {}


def _invalidate(model):
    # Never reuse a publication already observed to be damaged.
    with _lock:
        for directory in [key for key, value in _models.items() if value is model]:
            del _models[directory]


class RecordingStrategy(Protocol):
    """Boundary for future recording strategies, including PageRank."""
    version: str
    metadata: dict

    def has_vector(self, mbid: str) -> bool: ...
    def similar(self, mbid: str, limit: int, *, exclude_mbids: object = ()) -> list: ...
    def similarity(self, first: str, second: str) -> float: ...
    def shared_tags(self, first: str, second: str, *, limit: int = 20) -> list[str]: ...
    def project_tags(self, tags: list[str]): ...


class TagRecommendationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    strategy: Literal["tfidf_cosine"]
    seeds: list[UUID] = Field(min_length=1, max_length=10)
    limit: int = Field(default=10, ge=1, le=30, strict=True)
    exclude_recordings: list[UUID] = Field(default_factory=list, max_length=1000, alias="excludeRecordings")


def get_model() -> RecordingStrategy:
    directory = read_env("GRAPHU_TAG_MODEL_DIR").strip()
    if not directory:
        raise ServiceAPIError(503, "El modelo de etiquetas no está configurado.", "TAG_MODEL_UNAVAILABLE")
    with _lock:
        if directory not in _models:
            try:
                model = load_tag_model(directory)
            except (TagModelError, OSError, sqlite3.Error) as exc:
                raise ServiceAPIError(503, "El modelo de etiquetas no es válido.", "TAG_MODEL_INVALID") from exc
            if model is None:
                raise ServiceAPIError(503, "No hay un modelo de etiquetas publicado.", "TAG_MODEL_UNAVAILABLE")
            if not isinstance(model.metadata.get("dataset_version"), str) or not model.metadata["dataset_version"].strip():
                raise ServiceAPIError(503, "El modelo de etiquetas no es válido.", "TAG_MODEL_INVALID")
            try:
                # Validate the shards and recover document frequencies in one scan.
                _ = model.idf
            except (TagModelError, OSError, ValueError, KeyError, IndexError) as exc:
                raise ServiceAPIError(503, "El modelo de etiquetas no es válido.", "TAG_MODEL_INVALID") from exc
            _models[directory] = model
        return _models[directory]


def explain(model: RecordingStrategy, seeds: list[str], mbid: str, *, seed_vectors=None) -> dict:
    try:
        reasons = []
        for seed in seeds:
            vector_id = (seed_vectors or {}).get(seed, seed)
            score = model.similarity(vector_id, mbid)
            if score > 0:
                reasons.append({"seedId": seed, "score": score,
                                "sharedTags": model.shared_tags(vector_id, mbid, limit=10)})
        return {"recordingId": mbid, "score": max(r["score"] for r in reasons),
                "seedIds": [r["seedId"] for r in reasons],
                "sharedTags": list(dict.fromkeys(tag for r in reasons for tag in r["sharedTags"])),
                "reasons": reasons}
    except (TagModelError, OSError, sqlite3.Error, ValueError, KeyError, IndexError) as exc:
        _invalidate(model)
        raise ServiceAPIError(503, "El modelo de etiquetas no es válido.", "TAG_MODEL_INVALID") from exc


def choose_seed_vectors(model: RecordingStrategy, canonical_ids: dict[str, str]) -> dict[str, str]:
    try:
        return {seed: canonical if model.has_vector(canonical) else seed
                for seed, canonical in canonical_ids.items()}
    except (TagModelError, OSError, sqlite3.Error, ValueError, KeyError, IndexError) as exc:
        _invalidate(model)
        raise ServiceAPIError(503, "El modelo de etiquetas no es válido.", "TAG_MODEL_INVALID") from exc


def project_seed(model: RecordingStrategy, tags: list[str]):
    try:
        return model.project_tags(tags)
    except (TagModelError, OSError, sqlite3.Error, ValueError, KeyError, IndexError) as exc:
        _invalidate(model)
        raise ServiceAPIError(503, "El modelo de etiquetas no es válido.", "TAG_MODEL_INVALID") from exc


def calculate(model: RecordingStrategy, seeds: list[str], limit: int, excluded: set[str], *, defer_explanations=False, seed_vectors=None) -> dict:
    """Rank by maximum seed cosine, then MBID. Each seed has equal weight."""
    seeds = list(dict.fromkeys(seeds))
    seed_vectors = seed_vectors or {}
    excluded = set(excluded) | set(seeds) | {value for value in seed_vectors.values() if isinstance(value, str)}
    try:
        present = {seed: model.has_vector(seed_vectors.get(seed, seed)) for seed in seeds}
        candidates = {}
        has_candidates = {}
        seed_candidates = {}
        for seed in seeds:
            if present[seed]:
                matches = model.similar(seed_vectors.get(seed, seed), limit + 1, exclude_mbids=excluded)
                seed_candidates[seed] = matches
                has_candidates[seed] = bool(matches)
                for mbid, score in matches:
                    candidates[mbid] = max(candidates.get(mbid, 0.0), score)
        selected = sorted(candidates, key=lambda mbid: (-candidates[mbid], mbid))[:limit]
        recommendations = []
        for mbid in selected:
            recommendations.append({"recordingId": mbid, "score": candidates[mbid]} if defer_explanations else
                                   explain(model, [seed for seed in seeds if present[seed]], mbid, seed_vectors=seed_vectors))
        seed_results = []
        for seed in seeds:
            ids = ([] if defer_explanations else
                   [rec["recordingId"] for rec in recommendations if seed in rec["seedIds"]])
            status = ("no_vector" if not present[seed] else "recommended" if ids else
                      "limit" if has_candidates.get(seed) else "no_candidates")
            result = {"seedId": seed, "status": status, "recommendationIds": ids}
            if defer_explanations:
                inspected = set(selected[:max(0, limit - 1)])
                result["searchLimited"] = any(mbid not in inspected for mbid, _ in seed_candidates.get(seed, ()))
            seed_results.append(result)
        return {"strategy": "tfidf_cosine", "modelVersion": model.version,
                "datasetVersion": model.metadata["dataset_version"],
                "recommendations": recommendations, "seedResults": seed_results}
    except (TagModelError, OSError, sqlite3.Error, ValueError, KeyError, IndexError) as exc:
        _invalidate(model)
        raise ServiceAPIError(503, "El modelo de etiquetas no es válido.", "TAG_MODEL_INVALID") from exc


@router.post("/api/recommendations/tfidf", dependencies=[Depends(verify_internal_auth)])
def recommend_tags(body: TagRecommendationRequest):
    return calculate(get_model(), [str(seed) for seed in body.seeds], body.limit,
                     {str(item) for item in body.exclude_recordings})
