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


def test_rest_and_mcp_share_one_process() -> None:
    """One deploy, one cache, one set of rules — the point of §2.3."""
    with TestClient(create_app()) as client:
        assert client.get("/health").status_code == 200
        mcp = client.post("/mcp/", json=INITIALIZE, headers=MCP_HEADERS)
        assert mcp.status_code == 200
