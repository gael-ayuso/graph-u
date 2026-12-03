"""Autenticación interna servicio-a-servicio (Next.js <-> FastAPI) y errores controlados."""

from __future__ import annotations

import hmac

from fastapi import Header

from .config import get_settings

INTERNAL_AUTH_HEADER = "X-GraphU-Internal-Token"


class ServiceAPIError(Exception):
    """Error controlado con mensaje seguro para el cliente y código estable."""

    def __init__(self, status: int, detail: str, code: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail
        self.code = code


def internal_auth_status() -> str:
    """Devuelve el estado de la protección interna sin exponer el token."""
    settings = get_settings()
    if settings.internal_api_token:
        return "configured"
    if settings.require_internal_auth:
        return "required_unconfigured"
    return "disabled"


def verify_internal_auth(
    x_graphu_internal_token: str | None = Header(default=None, alias=INTERNAL_AUTH_HEADER),
) -> None:
    """Valida el token interno entre Next.js y FastAPI en tiempo constante."""
    settings = get_settings()
    expected = settings.internal_api_token
    provided = (x_graphu_internal_token or "").strip()

    if expected:
        if not provided or not hmac.compare_digest(provided, expected):
            raise ServiceAPIError(
                401,
                "Credencial interna inválida o ausente.",
                "INVALID_INTERNAL_AUTH",
            )
        return

    if settings.require_internal_auth:
        raise ServiceAPIError(
            503,
            "La autenticación interna del servicio musical no está configurada.",
            "INTERNAL_AUTH_MISCONFIGURED",
        )

    if provided:
        raise ServiceAPIError(
            401,
            "Credencial interna inválida o ausente.",
            "INVALID_INTERNAL_AUTH",
        )
