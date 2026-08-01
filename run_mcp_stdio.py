"""Run the MCP server over stdio, for local installation.

Streamable HTTP at `https://api.eldermind.io/mcp` is the primary transport. This
entry point exists for clients that prefer a local process (Claude Desktop
without a connector, an offline machine, a `.mcpb` bundle), and for developing
against the engine without running the web service.

    python run_mcp_stdio.py

The key comes from `ELDERMIND_DEV_API_KEY`, or falls back to the seeded
development key outside production.
"""

from __future__ import annotations

import sys

from app.auth import get_store
from app.config import get_settings
from app.mcp_server import build_mcp_server


def main() -> int:
    settings = get_settings()
    store = get_store()

    record = store.verify(settings.dev_api_key)
    if record is None:
        # stdout is the protocol channel — diagnostics must go to stderr or the
        # client sees corrupted JSON-RPC instead of an error message.
        print(
            "No usable API key. Set ELDERMIND_DEV_API_KEY, or point the client "
            "at https://api.eldermind.io/mcp with a bearer token.",
            file=sys.stderr,
        )
        return 1

    build_mcp_server(lambda: record).run(transport="stdio")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
