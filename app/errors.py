"""The error contract (§3.6 of the product plan).

Every failure leaves this service in the same envelope, with a stable `code` and
a `request_id`. That is the difference between an API a client can build against
and one they have to guess at: `INVALID_TIMEZONE` tells them to fix their input,
`CALCULATION_ERROR` tells them to send us the request id.

The engine already raises typed errors (`eldermind_core.core.errors`); this
module is the translation layer from those to HTTP.
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from eldermind_core.core.errors import EldermindCoreError

from app.config import get_settings

#: Engine error code -> HTTP status. Anything unmapped is a 500, which is the
#: honest answer: we did not anticipate it.
#:
#: Written as integers on purpose. Starlette renamed its 422 constant and
#: deprecated the old spelling; the number has not changed since RFC 4918 and
#: never will, so it is the more stable thing to depend on.
_STATUS_BY_CODE: dict[str, int] = {
    "INVALID_REQUEST": 400,
    "INVALID_API_KEY": 401,
    "INSUFFICIENT_CREDITS": 402,
    "SYSTEM_NOT_ENTITLED": 403,
    "SYSTEMS_NOT_CHOSEN": 403,
    "DETAIL_NOT_ENTITLED": 403,
    "TRANSITS_NOT_ENTITLED": 403,
    "UNKNOWN_KNOWLEDGE_KEY": 404,
    # Emitowane od zawsze przez handler 404 nizej, ale az do teraz nie bylo tu -
    # wiec `raise ApiError("NOT_FOUND", ...)` z kodu trasy dawalo 500. Katalog
    # bledow ogłaszal kod, ktorego zadna trasa nie mogla poprawnie podniesc.
    "NOT_FOUND": 404,
    "INVALID_TIMEZONE": 422,
    "AMBIGUOUS_LOCAL_TIME": 422,
    "DATE_OUT_OF_RANGE": 422,
    "GEOCODING_FAILED": 422,
    "HOUSE_SYSTEM_UNAVAILABLE": 422,
    "RATE_LIMITED": 429,
    "SERVICE_BUSY": 503,
    "CALCULATION_ERROR": 500,
}

#: Slug used to build the documentation link for each code.
_DOC_ANCHOR = {code: code.lower().replace("_", "-") for code in _STATUS_BY_CODE}


class ApiError(Exception):
    """An error raised by the API layer itself (auth, quota, rate limiting)."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        field: str | None = None,
        extra: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.field = field
        self.extra = extra or {}
        self.headers = headers or {}


def build_envelope(
    code: str,
    message: str,
    request_id: str,
    *,
    field: str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    settings = get_settings()
    error: dict[str, Any] = {
        "code": code,
        "message": message,
        "request_id": request_id,
        "docs_url": f"{settings.docs_url}/errors#{_DOC_ANCHOR.get(code, 'unknown')}",
    }
    if field:
        error["field"] = field
    error.update(extra or {})
    return {"error": error}


def status_for(code: str) -> int:
    return _STATUS_BY_CODE.get(code, status.HTTP_500_INTERNAL_SERVER_ERROR)


def _request_id(request: Request) -> str:
    return getattr(request.state, "request_id", "req_unknown")


def register_error_handlers(app: FastAPI) -> None:
    """Wire every failure path into the same envelope."""

    @app.exception_handler(EldermindCoreError)
    async def _engine_error(request: Request, exc: EldermindCoreError) -> JSONResponse:
        return JSONResponse(
            status_code=status_for(exc.code),
            content=build_envelope(
                exc.code, exc.message, _request_id(request), field=exc.field
            ),
        )

    @app.exception_handler(ApiError)
    async def _api_error(request: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse(
            status_code=status_for(exc.code),
            content=build_envelope(
                exc.code,
                exc.message,
                _request_id(request),
                field=exc.field,
                extra=exc.extra,
            ),
            headers=exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        # Surface the first offending field by name. FastAPI's default 422 body
        # is a nested list that clients end up writing a parser for.
        first = exc.errors()[0] if exc.errors() else {}
        location = [str(part) for part in first.get("loc", []) if part != "body"]
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content=build_envelope(
                "INVALID_REQUEST",
                first.get("msg", "Request body failed validation."),
                _request_id(request),
                field=".".join(location) or None,
            ),
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(
        request: Request, exc: StarletteHTTPException
    ) -> JSONResponse:
        code = {
            401: "INVALID_API_KEY",
            403: "SYSTEM_NOT_ENTITLED",
            404: "NOT_FOUND",
            429: "RATE_LIMITED",
        }.get(exc.status_code, "INVALID_REQUEST")
        return JSONResponse(
            status_code=exc.status_code,
            content=build_envelope(code, str(exc.detail), _request_id(request)),
            headers=getattr(exc, "headers", None),
        )

    @app.exception_handler(Exception)
    async def _unexpected(request: Request, exc: Exception) -> JSONResponse:
        # Deliberately opaque: the client gets a request id to quote at support,
        # not our stack trace. The detail belongs in the logs.
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content=build_envelope(
                "CALCULATION_ERROR",
                "An unexpected error occurred. Quote the request_id when reporting it.",
                _request_id(request),
            ),
        )
