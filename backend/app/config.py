"""Configuración validada del servicio musical GraphU (reutilizable por catálogo y motor)."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})
_ENV_FILE = Path(__file__).resolve().parents[2] / ".env.local"

DEFAULT_USER_AGENT = "GraphU/0.1 (proyecto academico)"
DEFAULT_DB_CONNECT_TIMEOUT = 2
DEFAULT_DB_STATEMENT_TIMEOUT_MS = 8000


def read_env(name: str) -> str:
    """Lee una variable de entorno o, si no está definida, la de `.env.local` en la raíz."""
    if name in os.environ:
        return os.environ[name]
    if _ENV_FILE.exists():
        for line in _ENV_FILE.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            key, sep, value = stripped.partition("=")
            if sep and key.strip() == name:
                return value.strip().strip('"').strip("'")
    return ""


def _parse_bool(raw: str, default: bool) -> bool:
    normalized = raw.strip().lower()
    if normalized in _TRUTHY:
        return True
    if normalized in _FALSY:
        return False
    return default


def _parse_int(raw: str, default: int, *, minimum: int, maximum: int) -> int:
    cleaned = raw.strip()
    if not cleaned:
        return default
    try:
        parsed = int(cleaned)
    except ValueError:
        return default
    return max(minimum, min(maximum, parsed))


def validate_postgres_dsn(raw_dsn: str) -> str:
    """Valida el DSN PostgreSQL (URI postgres/postgresql o conninfo libpq) sin exponer credenciales."""
    dsn = raw_dsn.strip()
    if not dsn:
        return ""
    if "://" in dsn:
        if dsn.lower().startswith(("postgresql://", "postgres://")):
            return dsn
        logger.warning("MUSICBRAINZ_DATABASE_URL tiene un esquema no soportado; se omite el catálogo local.")
        return ""
    return dsn


@dataclass(frozen=True)
class ServiceSettings:
    musicbrainz_database_url: str
    musicbrainz_user_agent: str
    lastfm_api_key: str
    internal_api_token: str
    require_internal_auth: bool
    allow_public_api_fallback: bool
    db_connect_timeout_seconds: int
    db_statement_timeout_ms: int
    db_read_only: bool = True

    def redacted_summary(self) -> dict[str, object]:
        """Resumen seguro para diagnósticos sin exponer secretos ni credenciales."""
        return {
            "hasLocalDatabaseUrl": bool(self.musicbrainz_database_url),
            "dbReadOnly": self.db_read_only,
            "dbConnectTimeoutSeconds": self.db_connect_timeout_seconds,
            "dbStatementTimeoutMs": self.db_statement_timeout_ms,
            "allowPublicApiFallback": self.allow_public_api_fallback,
            "internalAuthConfigured": bool(self.internal_api_token),
            "requireInternalAuth": self.require_internal_auth,
            "hasLastFmKey": bool(self.lastfm_api_key),
        }


def get_settings() -> ServiceSettings:
    """Construye y valida la configuración activa del servicio musical."""
    raw_dsn = read_env("MUSICBRAINZ_DATABASE_URL")
    return ServiceSettings(
        musicbrainz_database_url=validate_postgres_dsn(raw_dsn),
        musicbrainz_user_agent=read_env("MUSICBRAINZ_USER_AGENT").strip() or DEFAULT_USER_AGENT,
        lastfm_api_key=read_env("LASTFM_API_KEY").strip(),
        internal_api_token=read_env("GRAPHU_INTERNAL_API_TOKEN").strip(),
        require_internal_auth=_parse_bool(read_env("GRAPHU_REQUIRE_INTERNAL_AUTH"), default=False),
        allow_public_api_fallback=_parse_bool(read_env("MUSICBRAINZ_ALLOW_PUBLIC_FALLBACK"), default=True),
        db_connect_timeout_seconds=_parse_int(
            read_env("MUSICBRAINZ_DB_CONNECT_TIMEOUT"),
            DEFAULT_DB_CONNECT_TIMEOUT,
            minimum=1,
            maximum=30,
        ),
        db_statement_timeout_ms=_parse_int(
            read_env("MUSICBRAINZ_DB_STATEMENT_TIMEOUT_MS"),
            DEFAULT_DB_STATEMENT_TIMEOUT_MS,
            minimum=500,
            maximum=60_000,
        ),
        db_read_only=True,
    )
