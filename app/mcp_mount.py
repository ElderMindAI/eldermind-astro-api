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
from typing import Any, Awaitable, Callable, NamedTuple

from app.auth import ApiKeyRecord
from app.dependencies import new_request_id, resolve_bearer
from app.errors import ApiError
from app.mcp_server import build_mcp_server

#: Set by the ASGI middleware below, read by `current_api_key` inside a tool.
_current_key: ContextVar[ApiKeyRecord | None] = ContextVar(
    "eldermind_mcp_api_key", default=None
)

#: Same idea for the request id. A tool call recorded without one cannot be
#: found again from a customer's support ticket, which is the whole point of the
#: events page in the operator console (§6.5).
_current_request_id: ContextVar[str | None] = ContextVar(
    "eldermind_mcp_request_id", default=None
)


def current_request_id() -> str:
    """The id of the HTTP request this tool call arrived on.

    Falls back to a fresh id rather than a placeholder: stdio has no HTTP
    request at all, and an event tagged `req_unknown` would collide with every
    other event tagged the same way in the console's search.
    """
    return _current_request_id.get() or new_request_id()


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


async def _unauthorized(send: Callable) -> None:
    """401 pointing at the protected-resource metadata (RFC 9728).

    The body is a JSON-RPC error rather than an empty response, because a client
    that ignores the status code still has to be told something it can render —
    and `initialize` is a JSON-RPC call, so a JSON-RPC answer is what it expects.
    """
    import json

    from app.oauth_routes import unauthenticated_challenge

    body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": None,
            "error": {
                "code": -32001,
                "message": (
                    "Authentication required. Provide 'Authorization: Bearer "
                    "sk_live_...' or sign in through the connector flow."
                ),
            },
        }
    ).encode("utf-8")

    await send(
        {
            "type": "http.response.start",
            "status": 401,
            "headers": [
                (b"content-type", b"application/json"),
                (b"www-authenticate", unauthenticated_challenge().encode("latin-1")),
                (b"content-length", str(len(body)).encode("latin-1")),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


class MountedMcp(NamedTuple):
    """The mountable ASGI app plus the server whose lifespan must be run.

    Mounting an ASGI sub-application does not run its lifespan — Starlette only
    runs the lifespan of the outermost app. The MCP session manager starts its
    task group there, so without wiring it into the parent's lifespan every
    request fails with "Task group is not initialized". Hence this pair: the
    caller mounts `app` and awaits `session_manager.run()` for the process
    lifetime.
    """

    app: Callable[..., Awaitable[Any]]
    server: Any


def make_authenticated_mcp_app() -> MountedMcp:
    """Build an ASGI app serving MCP at `/mcp`, authenticated per request."""
    from mcp.server.transport_security import TransportSecuritySettings

    from app.config import get_settings

    settings = get_settings()
    server = build_mcp_server(current_api_key, current_request_id)
    inner = server.streamable_http_app(
        streamable_http_path="/",
        # DNS-rebinding protection. The public hostname has to be declared or
        # every request through nginx comes back 421 Misdirected Request.
        transport_security=TransportSecuritySettings(
            allowed_hosts=settings.allowed_hosts,
            allowed_origins=["*"],
        ),
    )

    async def app(scope: dict, receive: Callable, send: Callable) -> None:
        if scope["type"] != "http":
            await inner(scope, receive, send)
            return

        # Accepts a raw API key or an OAuth access token — Cursor sends the
        # first, Claude.ai the second, and the tools cannot tell them apart.
        token = _extract_bearer(scope.get("headers", []))
        record = resolve_bearer(token) if token else None

        if record is None:
            # **Refuse at the transport, not inside the tool.**
            #
            # Letting an unauthenticated `initialize` through looked harmless —
            # every tool checks the key anyway and answers with a readable
            # error. It is not: RFC 9728 says a client discovers the login flow
            # from a 401 carrying `WWW-Authenticate`, and a chat connector that
            # never sees one has no reason to ask the user to sign in. It adds
            # the server, reports success, and then fails on every single call.
            #
            # Found by pointing a real Claude.ai connector at this: the OAuth
            # implementation was complete and correct, and unreachable, because
            # nothing ever told the client it was there.
            await _unauthorized(send)
            return

        reset_token = _current_key.set(record)
        # One id per HTTP request, so several tool calls carried on the same
        # streamable-HTTP request share it — the same relationship a REST client
        # gets between its request and the `X-Request-Id` it is handed back.
        reset_request = _current_request_id.set(new_request_id())
        try:
            await inner(scope, receive, send)
        finally:
            _current_request_id.reset(reset_request)
            _current_key.reset(reset_token)

    return MountedMcp(app=app, server=server)
