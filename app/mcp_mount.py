"""Mounting the MCP server inside the REST application.

The MCP SDK builds its own Starlette app for the streamable-HTTP transport, so
it is mounted as a sub-application at `/mcp` rather than reimplemented as FastAPI
routes. Two things have to be bridged:

* **Authentication.** MCP tools are plain async functions with no request
  object. A context variable carries the authenticated key from the ASGI
  middleware down into whichever tool ends up running.
* **Errors.** An exception escaping a tool becomes an opaque protocol error the
  model cannot act on. They are caught and rendered as text that tells the model
  what happened and what to do — which is the difference between a model
  relaying "your quota is exhausted" and one inventing a chart.
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import Any, Awaitable, Callable

from app.auth import ApiKeyRecord, get_store
from app.errors import ApiError
from app.mcp_server import build_mcp_server, render_engine_error

#: Set by the ASGI middleware below, read by `current_api_key` inside a tool.
_current_key: ContextVar[ApiKeyRecord | None] = ContextVar(
    "eldermind_mcp_api_key", default=None
)


def current_api_key() -> ApiKeyRecord:
    record = _current_key.get()
    if record is None:
        raise ApiError(
            "INVALID_API_KEY",
            "No API key on this MCP session. Configure the server with "
            "'Authorization: Bearer sk_live_...' in your MCP client, or sign in "
            "through the connector flow.",
        )
    return record


def _extract_bearer(headers: list[tuple[bytes, bytes]]) -> str | None:
    for name, value in headers:
        if name.lower() == b"authorization":
            scheme, _, token = value.decode("latin-1").partition(" ")
            if scheme.lower() == "bearer" and token.strip():
                return token.strip()
    return None


def make_authenticated_mcp_app() -> Callable[..., Awaitable[Any]]:
    """Return an ASGI app serving MCP at `/mcp`, authenticated per request."""
    server = build_mcp_server(current_api_key)
    inner = server.streamable_http_app(streamable_http_path="/")

    async def app(scope: dict, receive: Callable, send: Callable) -> None:
        if scope["type"] != "http":
            await inner(scope, receive, send)
            return

        token = _extract_bearer(scope.get("headers", []))
        record = get_store().verify(token) if token else None
        reset_token = _current_key.set(record)
        try:
            await inner(scope, receive, send)
        finally:
            _current_key.reset(reset_token)

    return app


def wrap_tool_errors(func: Callable[..., Awaitable[str]]) -> Callable[..., Awaitable[str]]:
    """Render exceptions as model-readable text instead of protocol errors."""

    async def wrapper(*args: Any, **kwargs: Any) -> str:
        try:
            return await func(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 - the model must see the reason
            return render_engine_error(exc)

    wrapper.__name__ = func.__name__
    return wrapper
