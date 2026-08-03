"""The streamable-HTTP transport at `/mcp`, exercised over real HTTP.

The unit tests call the tools directly. This one goes through the mounted ASGI
app the way Cursor or Claude actually would: an MCP `initialize` handshake with
a bearer token, over the same port as the REST API.
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

pytest.importorskip("mcp", reason="MCP SDK not installed")

from app.main import create_app  # noqa: E402

from tests.conftest import DEV_KEY  # noqa: E402

MCP_HEADERS = {
    "Authorization": f"Bearer {DEV_KEY}",
    "Content-Type": "application/json",
    # The transport negotiates on Accept; a client sending only JSON gets a 406.
    "Accept": "application/json, text/event-stream",
}

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "eldermind-tests", "version": "1.0"},
    },
}


def _parse(response) -> dict:
    """Read a JSON-RPC reply from either a JSON body or an SSE stream."""
    if response.headers.get("content-type", "").startswith("text/event-stream"):
        for line in response.text.splitlines():
            if line.startswith("data: "):
                return json.loads(line[6:])
        raise AssertionError(f"No data frame in stream: {response.text!r}")
    return response.json()


def test_mcp_handshake_over_http() -> None:
    with TestClient(create_app()) as client:
        response = client.post("/mcp/", json=INITIALIZE, headers=MCP_HEADERS)

    assert response.status_code == 200, response.text
    payload = _parse(response)
    result = payload["result"]

    assert result["serverInfo"]["name"] == "eldermind-astro"
    assert "tools" in result["capabilities"]
    # The instructions are what a model reads before choosing a tool.
    assert "resolve_birth_data" in result["instructions"]


def test_the_url_without_a_trailing_slash_works_too() -> None:
    """`/mcp` is the URL a user pastes into a connector, not `/mcp/`.

    Starlette's Mount used to answer the first with a 307 to the second. A
    client following that redirect is entitled to drop the `Authorization`
    header — and enough of them do that the retry arrived anonymous and was
    refused. The symptom is a connector that "cannot authenticate" against a
    server whose credentials are perfectly correct.
    """
    with TestClient(create_app()) as client:
        response = client.post(
            "/mcp", json=INITIALIZE, headers=MCP_HEADERS, follow_redirects=False
        )

    assert response.status_code == 200, response.text
    assert _parse(response)["result"]["serverInfo"]["name"] == "eldermind-astro"


def test_mcp_without_a_credential_points_at_the_login_flow() -> None:
    """The gap that made the OAuth implementation unreachable.

    `/mcp` used to accept an unauthenticated `initialize` and only refuse later,
    inside each tool. That reads as harmless — the tool's error message is
    perfectly clear — but a chat connector discovers the login flow from a 401
    carrying `WWW-Authenticate` (RFC 9728) and from nothing else. Without one,
    Claude.ai adds the server, reports success, and then fails on every call,
    never having asked the user to sign in.

    The whole OAuth 2.1 flow was already built and tested when this was found.
    It was simply never announced.
    """
    with TestClient(create_app()) as client:
        response = client.post(
            "/mcp/",
            json=INITIALIZE,
            headers={k: v for k, v in MCP_HEADERS.items() if k != "Authorization"},
        )

    assert response.status_code == 401, response.text
    challenge = response.headers["WWW-Authenticate"]
    assert "resource_metadata=" in challenge
    assert "oauth-protected-resource" in challenge
    # A JSON-RPC caller gets a JSON-RPC answer, not an empty body.
    assert response.json()["error"]["code"] == -32001


def test_mcp_rejects_a_credential_that_is_not_valid() -> None:
    with TestClient(create_app()) as client:
        response = client.post(
            "/mcp/",
            json=INITIALIZE,
            headers={**MCP_HEADERS, "Authorization": "Bearer sk_live_nonsense"},
        )

    assert response.status_code == 401


def test_rest_and_mcp_share_one_process() -> None:
    """One deploy, one cache, one set of rules — the point of §2.3."""
    with TestClient(create_app()) as client:
        assert client.get("/health").status_code == 200
        mcp = client.post("/mcp/", json=INITIALIZE, headers=MCP_HEADERS)
        assert mcp.status_code == 200
