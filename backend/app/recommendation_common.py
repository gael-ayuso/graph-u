"""Shared contracts, validation, and exclusion helpers for recommendation engines."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, StrictBool, field_validator

from . import musicbrainz as mb
from . import musicbrainz_db as mb_db
from .auth import ServiceAPIError


def canonical_uuid(value: str) -> str:
    """Normalize UUIDs received from MusicBrainz as well as client input."""
    try:
        return str(UUID(value))
    except (ValueError, TypeError, AttributeError):
        return value


def validate_uuid(value) -> UUID:
    """Validate a strict 36-character hyphenated UUID string."""
    if not isinstance(value, str) or len(value) != 36:
        raise ValueError("Invalid UUID")
    try:
        parsed = UUID(value)
    except ValueError as error:
        raise ValueError("Invalid UUID") from error
    if str(parsed) != value.lower():
        raise ValueError("Invalid UUID")
    return parsed


def normalize_title(title: str) -> str:
    """Normalize recording titles for version-level deduplication and exclusion."""
    return title.strip().casefold()


def fresh_call(function, *args):
    """Bypass long-lived catalogue caches when persistent rejects require identity safety."""
    return getattr(function, "__wrapped__", function)(*args)


class ExcludedVersion(BaseModel):
    artist_id: UUID = Field(alias="artistId")
    title: str

    @field_validator("artist_id", mode="before")
    @classmethod
    def validate_artist(cls, value):
        return validate_uuid(value)

    @field_validator("title", mode="before")
    @classmethod
    def validate_title(cls, value):
        if not isinstance(value, str) or not value.strip():
            raise ValueError("Title must not be empty")
        return value


class RecommendationRequest(BaseModel):
    seeds: list[UUID] = Field(min_length=1, max_length=10)
    strategy: Literal["hybrid", "tfidf_cosine", "graph_pagerank", "weighted_hybrid"] = "hybrid"
    discovery_mode: Literal["conservative", "balanced", "adventurous"] = Field("balanced", alias="discoveryMode")
    allow_explicit: StrictBool = Field(True, alias="allowExplicit")
    preferred_tags: list[str] = Field(default_factory=list, max_length=30, alias="preferredTags")
    limit: int = Field(10, ge=1, le=30)
    exclude_artists: list[UUID] = Field(default_factory=list, max_length=200, alias="excludeArtists")
    exclude_recordings: list[UUID] = Field(default_factory=list, max_length=200, alias="excludeRecordings")
    rejected_recording_ids: list[UUID] = Field(default_factory=list, alias="rejectedRecordingIds")
    exclude_versions: list[ExcludedVersion] = Field(default_factory=list, max_length=200, alias="excludeVersions")

    @field_validator("seeds", "exclude_artists", "exclude_recordings", "rejected_recording_ids", mode="before")
    @classmethod
    def validate_ids(cls, value):
        if isinstance(value, list):
            return [validate_uuid(item) for item in value]
        return value

    @field_validator("limit", mode="before")
    @classmethod
    def validate_limit(cls, value):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or (isinstance(value, float) and not value.is_integer()):
            raise ValueError("Limit must be an integer")
        return value

    @field_validator("preferred_tags", mode="before")
    @classmethod
    def validate_tags(cls, value):
        if not isinstance(value, list) or len(value) > 30:
            raise ValueError("Preferred tags must be a list of at most 30 tags")
        if any(not isinstance(tag, str) or not 1 <= len(tag.strip()) <= 40 for tag in value):
            raise ValueError("Each preferred tag must contain 1 to 40 characters")
        return list(dict.fromkeys(tag.strip().casefold() for tag in value))


def excluded_version_set(items: Iterable[ExcludedVersion]) -> set[tuple[str, str]]:
    """Build normalized (artist_id, title) pairs for excluded versions."""
    return {(str(item.artist_id), normalize_title(item.title)) for item in items}


def resolve_recording_exclusions(seen: set[str], rejected: set[str]) -> tuple[set[str], bool, int]:
    """Resolve all IDs locally; in public fallback resolve persistent rejects only."""
    local = mb.active_source() == "local_db"
    before = mb.catalog_source_revision()
    # Choose the complete input independently of the source snapshot. The
    # resolver itself limits public fallback to persistent rejects.
    requested = seen | rejected
    resolved = (
        mb.resolve_recording_ids(requested)
        if requested == rejected
        else mb.resolve_recording_ids(requested, fallback_ids=rejected)
    )
    if set(resolved) != requested:
        raise ValueError("incomplete recording identity mapping")
    local = mb.active_source() == "local_db"
    revision = mb.catalog_source_revision()
    if requested and revision != before:
        raise mb.MusicBrainzError(
            "La fuente del catálogo cambió durante la verificación.",
            503,
            "CATALOG_UNAVAILABLE",
        )
    return {str(validate_uuid(value)) for value in resolved.values()}, local, revision


def resolve_exclusions_or_raise(
    seen: set[str],
    rejected: set[str],
    *,
    local_required_code: str,
    unavailable_code: str,
) -> tuple[set[str], bool, int]:
    """Resolve recording exclusions and translate catalogue failures to ServiceAPIError."""
    try:
        return resolve_recording_exclusions(seen, rejected)
    except mb.MusicBrainzError as exc:
        if exc.code == "TFIDF_LOCAL_CATALOG_REQUIRED":
            raise ServiceAPIError(
                503,
                "Resolver más de cuatro rechazos requiere un catálogo local disponible.",
                local_required_code,
            ) from exc
        raise ServiceAPIError(
            503,
            "No se pudieron resolver las exclusiones del catálogo.",
            unavailable_code,
        ) from exc
    except (ValueError, TypeError, AttributeError) as exc:
        raise ServiceAPIError(
            503,
            "No se pudieron resolver las exclusiones del catálogo.",
            unavailable_code,
        ) from exc


def check_exclusion_source(revision: int | None, code: str) -> None:
    """Abort if the active catalogue source changed since exclusions were checked."""
    if revision is not None:
        mb.active_source()
        if mb.catalog_source_revision() != revision:
            raise ServiceAPIError(
                503,
                "La fuente del catálogo cambió durante la verificación. Inténtalo de nuevo.",
                code,
            )


def expand_local_artist_exclusions(
    dsn: str,
    excluded_artists: set[str],
    excluded_versions: set[tuple[str, str]],
    *,
    error_detail: str,
    error_code: str,
) -> tuple[set[str], set[tuple[str, str]]]:
    """Resolve local MusicBrainz artist redirects and expand excluded artists/versions."""
    requested_artists = excluded_artists | {artist for artist, _ in excluded_versions}
    if not requested_artists:
        return set(excluded_artists), set(excluded_versions)
    resolved = mb_db.resolve_artist_ids(dsn, requested_artists)
    if set(resolved) != requested_artists:
        raise ServiceAPIError(503, error_detail, error_code)
    expanded_artists = excluded_artists | {resolved[artist] for artist in excluded_artists}
    expanded_versions = excluded_versions | {
        (resolved[artist], title) for artist, title in excluded_versions
    }
    return expanded_artists, expanded_versions


def make_seed_result(
    *,
    seed_id: str,
    title: str,
    artist: str,
    artist_id: str | None,
    status: str,
    message: str,
    recommendation_ids: list[str],
    search_limited: bool,
) -> dict:
    """Build a uniform per-seed status payload across all recommendation strategies."""
    return {
        "seedId": seed_id,
        "title": title,
        "artist": artist,
        "artistId": artist_id,
        "status": status,
        "message": message,
        "recommendationIds": recommendation_ids,
        "searchLimited": search_limited,
    }
