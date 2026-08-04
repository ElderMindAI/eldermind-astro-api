"""Tests for durable OAuth tokens (Faza 10).

The failure these guard against was quiet and looked random: client
registrations survived a restart but the tokens issued against them did not, so
every `pm2 restart` ended every MCP session. The user saw a connector that
worked yesterday asking them to sign in again, with nothing in any log to
connect it to a deploy.

Two properties, and the second is not about restarts at all:

1. A token issued before a restart still works after one.
2. **The database never holds a usable token.** A bearer token stored in plain
   text is a working credential — the same thing `hash_key` exists to prevent
   for API keys, and there is no reason to hold these to a weaker standard.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from app.auth import hash_key
from app.oauth import EldermindOAuthProvider, get_provider, reset_provider


class FakeStorage:
    """Records what would have been written, like the persistence tests do."""

    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.rows = rows or []
        self.inserted: list[tuple[str, list[dict[str, Any]]]] = []
        self.deleted: list[tuple[str, dict[str, str]]] = []

    async def select(self, table: str, params: dict[str, str] | None = None):
        return self.rows if table == "oauth_tokens" else []

    async def insert(self, table: str, rows: list[dict[str, Any]], upsert: bool = False):
        self.inserted.append((table, rows))

    async def delete(self, table: str, filters: dict[str, str]):
        self.deleted.append((table, filters))

    async def update(self, table: str, filters, patch):
        pass


@pytest.fixture
def storage(monkeypatch) -> FakeStorage:
    fake = FakeStorage()
    monkeypatch.setattr("app.oauth.get_storage", lambda: fake)
    return fake


@pytest.fixture
def provider(storage):
    reset_provider()
    yield get_provider()
    reset_provider()


async def test_issued_tokens_are_written_through(provider, storage) -> None:
    issued = await provider._issue("client-1", ["read"], "key-1")

    assert storage.inserted, "the token was handed out without being written"
    table, rows = storage.inserted[0]
    assert table == "oauth_tokens"
    assert {r["kind"] for r in rows} == {"access", "refresh"}
    assert all(r["key_id"] == "key-1" for r in rows)
    assert all(r["client_id"] == "client-1" for r in rows)


async def test_the_database_never_holds_a_usable_token(provider, storage) -> None:
    """The property that matters even when nothing ever restarts."""
    issued = await provider._issue("client-1", ["read"], "key-1")
    _, rows = storage.inserted[0]

    written = repr(rows)
    assert issued.access_token not in written, "access token stored in the clear"
    assert issued.refresh_token not in written, "refresh token stored in the clear"

    # What is stored is the peppered HMAC, and it is what the lookup uses.
    hashes = {r["token_hash"] for r in rows}
    assert hash_key(issued.access_token) in hashes
    assert hash_key(issued.refresh_token) in hashes


async def test_a_token_survives_a_restart(monkeypatch) -> None:
    """The whole point: yesterday's connector still works after a deploy."""
    seed_storage = FakeStorage()
    monkeypatch.setattr("app.oauth.get_storage", lambda: seed_storage)
    reset_provider()
    issued = await get_provider()._issue("client-1", ["read"], "key-1")

    # A fresh process, holding only what the database holds.
    _, written = seed_storage.inserted[0]
    restarted_storage = FakeStorage(rows=written)
    monkeypatch.setattr("app.oauth.get_storage", lambda: restarted_storage)
    restarted = EldermindOAuthProvider()
    await restarted._load_tokens(restarted_storage)

    recovered = await restarted.load_access_token(issued.access_token)
    assert recovered is not None, "the connector was logged out by the restart"
    assert recovered.client_id == "client-1"
    assert restarted.subjects[hash_key(issued.access_token)] == "key-1"

    reset_provider()


async def test_expired_rows_are_not_restored(monkeypatch) -> None:
    """Loading a token only to refuse it on first use buys nothing."""
    expired = datetime.now(timezone.utc) - timedelta(hours=1)
    storage = FakeStorage(
        rows=[
            {
                "token_hash": "whatever",
                "kind": "access",
                "client_id": "client-1",
                "key_id": "key-1",
                "scopes": ["read"],
                "expires_at": expired.isoformat(),
            }
        ]
    )
    monkeypatch.setattr("app.oauth.get_storage", lambda: storage)

    state = EldermindOAuthProvider()
    assert await state._load_tokens(storage) == 0
    assert state.access_tokens == {}


async def test_rotation_deletes_the_old_refresh_token(provider, storage) -> None:
    """A rotated token must not survive in the database after its replacement.

    Otherwise the next restart resurrects a credential the rotation was supposed
    to kill — which is worse than never having persisted it at all.
    """
    issued = await provider._issue("client-1", ["read"], "key-1")
    old_hash = hash_key(issued.refresh_token)

    class Client:
        client_id = "client-1"

    refresh = provider.refresh_tokens[old_hash]
    await provider.exchange_refresh_token(Client(), refresh, ["read"])

    assert ("oauth_tokens", {"token_hash": f"eq.{old_hash}"}) in storage.deleted
    assert old_hash not in provider.refresh_tokens


async def test_a_missing_table_does_not_stop_startup(monkeypatch) -> None:
    """The SQL is applied by hand in Supabase Studio, so it may not be there yet.

    Refusing to start would turn a forgotten migration into an outage of the
    whole service, including the REST API that does not use tokens at all.
    """

    class BrokenStorage(FakeStorage):
        async def select(self, table, params=None):
            raise RuntimeError('relation "oauth_tokens" does not exist')

    broken = BrokenStorage()
    state = EldermindOAuthProvider()
    assert await state._load_tokens(broken) == 0

