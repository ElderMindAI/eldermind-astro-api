"""Tests for durable key storage.

The failure these guard against is quiet and expensive: a customer copies a key
out of the one-time reveal screen, we restart the process, and their key stops
working with no error anywhere. Everything below is about making sure the
database learns about a key before the customer does — and that the deferred
writes, which exist for speed, never lose the things that matter.

No network here. A fake PostgREST client records what would have been written,
which is the interesting part anyway: *what* we send, not that httpx works.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.auth import (
    ApiKeyRecord,
    PersistentKeyStore,
    UsageEvent,
    key_lookup_hash,
)
from app.storage import SupabaseUnavailable


class FakeStorage:
    """Stand-in for `SupabaseClient` that remembers every call."""

    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.rows = rows or []
        self.inserted: list[tuple[str, list[dict[str, Any]]]] = []
        self.updated: list[tuple[str, dict[str, str], dict[str, Any]]] = []
        self.fail_inserts = False

    async def select(self, table: str, params: dict[str, str] | None = None):
        return self.rows

    async def insert(self, table: str, rows: list[dict[str, Any]], upsert: bool = False):
        if self.fail_inserts:
            raise RuntimeError("database is down")
        self.inserted.append((table, rows))

    async def update(self, table: str, filters: dict[str, str], patch: dict[str, Any]):
        self.updated.append((table, filters, patch))


@pytest.fixture
def storage(monkeypatch) -> FakeStorage:
    fake = FakeStorage()
    monkeypatch.setattr("app.auth.get_storage", lambda: fake)
    return fake


@pytest.fixture
def store(storage: FakeStorage) -> PersistentKeyStore:
    return PersistentKeyStore()


# --- Minting ---------------------------------------------------------------


async def test_minting_writes_before_returning_the_key(
    store: PersistentKeyStore, storage: FakeStorage
) -> None:
    """The reveal screen shows the key once. It must already be durable."""
    raw, record = await store.create_persistent(name="panel", plan="all_access")

    assert storage.inserted, "key was handed out without ever being written"
    table, rows = storage.inserted[0]
    assert table == "api_keys"
    assert rows[0]["key_id"] == record.key_id
    # The lookup index has to match, or the key is unverifiable after a restart.
    assert rows[0]["key_lookup"] == key_lookup_hash(raw)


async def test_written_row_never_contains_the_plaintext_key(
    store: PersistentKeyStore, storage: FakeStorage
) -> None:
    raw, _ = await store.create_persistent()

    serialised = repr(storage.inserted[0][1])
    assert raw not in serialised
    assert "hmac-sha256$" in serialised


async def test_failed_write_does_not_leave_a_phantom_key(
    store: PersistentKeyStore, storage: FakeStorage
) -> None:
    """A key the database rejected must not work in this process either.

    Otherwise it works until the next restart and then vanishes — the exact
    class of bug persistence was added to remove.
    """
    storage.fail_inserts = True

    with pytest.raises(RuntimeError):
        await store.create_persistent()

    assert store._by_lookup == {}


async def test_minting_without_storage_refuses_rather_than_pretending(
    monkeypatch,
) -> None:
    monkeypatch.setattr("app.auth.get_storage", lambda: None)
    store = PersistentKeyStore()

    with pytest.raises(SupabaseUnavailable):
        await store.create_persistent()


# --- Loading ---------------------------------------------------------------


async def test_load_restores_a_working_key(monkeypatch) -> None:
    """The whole point: a key minted before a restart still verifies after it."""
    seed = PersistentKeyStore()
    fake = FakeStorage()
    monkeypatch.setattr("app.auth.get_storage", lambda: fake)
    raw, original = await seed.create_persistent(name="survivor", plan="starter")

    # A fresh process, with only what the database holds.
    fake.rows = fake.inserted[0][1]
    restarted = PersistentKeyStore()
    assert await restarted.load() == 1

    recovered = restarted.verify(raw)
    assert recovered is not None
    assert recovered.key_id == original.key_id
    assert recovered.name == "survivor"
    assert recovered.plan == "starter"


async def test_load_preserves_revocation(monkeypatch) -> None:
    """A revoked key must not come back to life on restart."""
    fake = FakeStorage(
        rows=[
            {
                "key_id": "abc123",
                "user_id": None,
                "key_prefix": "sk_live_aaaa",
                "key_hash": "$argon2id$fake",
                "key_lookup": "lookup-hash",
                "name": "revoked",
                "plan": "free",
                "entitlements": ["*"],
                "credits_limit": 250,
                "credits_used": 10,
                "rate_limit_rpm": 10,
                "revoked_at": "2026-08-01T10:00:00+00:00",
                "last_used_at": None,
                "created_at": "2026-07-01T10:00:00+00:00",
            }
        ]
    )
    monkeypatch.setattr("app.auth.get_storage", lambda: fake)

    store = PersistentKeyStore()
    await store.load()

    record = store.get_by_id("abc123")
    assert record is not None
    assert record.revoked_at is not None


# --- Revoking --------------------------------------------------------------


async def test_revoking_works_without_the_plaintext(
    store: PersistentKeyStore, storage: FakeStorage
) -> None:
    """Nobody holds the key any more — not even us. Revocation takes an id."""
    _, record = await store.create_persistent()

    assert await store.revoke_persistent(record.key_id) is True

    table, filters, patch = storage.updated[-1]
    assert table == "api_keys"
    assert filters == {"key_id": f"eq.{record.key_id}"}
    assert patch["revoked_at"] is not None


async def test_revoking_an_unknown_key_reports_failure(
    store: PersistentKeyStore,
) -> None:
    assert await store.revoke_persistent("not-a-key") is False


# --- Deferred writes -------------------------------------------------------


async def test_charges_are_buffered_then_written(
    store: PersistentKeyStore, storage: FakeStorage
) -> None:
    """Credits must not cost a database round-trip in the hot path (§2.5)."""
    _, record = await store.create_persistent()
    storage.updated.clear()

    store.charge(record, 6)
    assert storage.updated == [], "charging hit the network synchronously"

    await store.flush()
    _, filters, patch = storage.updated[-1]
    assert filters == {"key_id": f"eq.{record.key_id}"}
    assert patch["credits_used"] == 6


async def test_flush_clears_the_buffer(
    store: PersistentKeyStore, storage: FakeStorage
) -> None:
    """A second flush must not re-write the same events."""
    _, record = await store.create_persistent()
    store.record_usage(_event(record.key_id))

    await store.flush()
    inserted_after_first = len(storage.inserted)

    await store.flush()
    assert len(storage.inserted) == inserted_after_first


async def test_persisted_usage_events_carry_no_personal_data(
    store: PersistentKeyStore, storage: FakeStorage
) -> None:
    """§7.2, extended to the durable copy.

    The in-memory guarantee was already tested. Persistence created a second
    place this could leak, so it gets the same guard: no birth date, no name,
    no coordinates, ever.
    """
    _, record = await store.create_persistent()
    store.record_usage(_event(record.key_id))
    await store.flush()

    rows = [rows for table, rows in storage.inserted if table == "usage_events"]
    assert rows, "no usage event was written"
    written = repr(rows)
    for forbidden in ("1993-09-01", "Kowalski", "52.2297", "21.0122", "birth"):
        assert forbidden not in written


async def test_channel_is_recorded_so_mcp_share_is_measurable(
    store: PersistentKeyStore, storage: FakeStorage
) -> None:
    """The MCP share of traffic drives the distribution decision (§6.5)."""
    _, record = await store.create_persistent()
    store.record_usage(_event(record.key_id, channel="mcp"))
    await store.flush()

    rows = next(rows for table, rows in storage.inserted if table == "usage_events")
    assert rows[0]["channel"] == "mcp"


def _event(key_id: str, channel: str = "rest") -> UsageEvent:
    return UsageEvent(
        api_key_id=key_id,
        endpoint="/v1/human-design/chart",
        system="human_design",
        credits=1,
        cached=False,
        duration_ms=12,
        status_code=200,
        request_id="req_test",
        channel=channel,
    )


# --- OAuth client registrations --------------------------------------------
#
# Same failure as the keys, one layer up: a connector registers itself once
# through DCR and expects to keep working. Before this, the registration lived
# only in the process, so the next `pm2 restart` broke Claude.ai's connector with
# no signal the user could act on — the plugin just stopped.


@pytest.fixture
def oauth_storage(monkeypatch) -> FakeStorage:
    fake = FakeStorage()
    monkeypatch.setattr("app.oauth.get_storage", lambda: fake)
    return fake


def _client_info(client_id: str = "client-1"):
    from mcp.shared.auth import OAuthClientInformationFull

    return OAuthClientInformationFull.model_validate(
        {
            "client_id": client_id,
            "client_name": "Claude",
            "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
            "scope": "astro:read",
        }
    )


async def test_registration_is_written_before_it_is_usable(
    oauth_storage: FakeStorage,
) -> None:
    from app.oauth import EldermindOAuthProvider

    provider = EldermindOAuthProvider()
    await provider.register_client(_client_info())

    table, rows = oauth_storage.inserted[0]
    assert table == "oauth_clients"
    assert rows[0]["client_id"] == "client-1"
    assert rows[0]["redirect_uris"] == ["https://claude.ai/api/mcp/auth_callback"]


async def test_failed_write_does_not_leave_a_phantom_registration(
    oauth_storage: FakeStorage,
) -> None:
    """It would work until the next deploy, then fail without explanation."""
    from app.oauth import EldermindOAuthProvider

    oauth_storage.fail_inserts = True
    provider = EldermindOAuthProvider()

    with pytest.raises(RuntimeError):
        await provider.register_client(_client_info())

    assert provider.clients == {}


async def test_registration_survives_a_restart(oauth_storage: FakeStorage) -> None:
    from app.oauth import EldermindOAuthProvider

    provider = EldermindOAuthProvider()
    await provider.register_client(_client_info())

    oauth_storage.rows = oauth_storage.inserted[0][1]
    restarted = EldermindOAuthProvider()
    assert await restarted.load() == 1

    recovered = await restarted.get_client("client-1")
    assert recovered is not None
    assert recovered.client_name == "Claude"


async def test_blocking_hides_the_client_and_kills_its_tokens(
    oauth_storage: FakeStorage,
) -> None:
    """The button only means something if it takes effect immediately."""
    from mcp.server.auth.provider import AccessToken

    from app.oauth import EldermindOAuthProvider

    provider = EldermindOAuthProvider()
    await provider.register_client(_client_info())
    provider.access_tokens["tok"] = AccessToken(
        token="tok", client_id="client-1", scopes=["astro:read"], expires_at=None
    )
    provider.subjects["tok"] = "key-1"

    assert await provider.block_client("client-1") is True

    assert await provider.get_client("client-1") is None
    assert provider.resolve("tok") is None
    table, filters, patch = oauth_storage.updated[-1]
    assert (table, filters) == ("oauth_clients", {"client_id": "eq.client-1"})
    assert patch["blocked_at"] is not None


async def test_a_block_survives_a_restart(oauth_storage: FakeStorage) -> None:
    """Otherwise a misbehaving connector comes back at the next deploy."""
    from app.oauth import EldermindOAuthProvider

    provider = EldermindOAuthProvider()
    await provider.register_client(_client_info())
    await provider.block_client("client-1")

    row = dict(oauth_storage.inserted[0][1][0])
    row["blocked_at"] = "2026-08-03T10:00:00+00:00"
    oauth_storage.rows = [row]

    restarted = EldermindOAuthProvider()
    await restarted.load()
    assert await restarted.get_client("client-1") is None


async def test_console_listing_counts_tokens_without_naming_people(
    oauth_storage: FakeStorage,
) -> None:
    from mcp.server.auth.provider import AccessToken

    from app.oauth import EldermindOAuthProvider

    secret = "mcp_at_UNIQUE_SECRET_VALUE"
    provider = EldermindOAuthProvider()
    await provider.register_client(_client_info())
    provider.access_tokens[secret] = AccessToken(
        token=secret, client_id="client-1", scopes=["astro:read"], expires_at=None
    )
    provider.subjects[secret] = "key-1"

    row = provider.describe_clients()[0]
    assert row["client_name"] == "Claude"
    assert row["active_tokens"] == 1
    assert row["key_ids"] == ["key-1"]
    # The token itself is a credential; it has no business in a list view.
    assert secret not in repr(row)


# --- In-memory hygiene -----------------------------------------------------


def test_memory_window_does_not_grow_without_bound() -> None:
    """A process that runs for weeks must not accumulate events forever."""
    store = PersistentKeyStore()
    for _ in range(1_200):
        store.record_usage(_event("k"))

    assert len(store.usage_events) == 1_000


def test_for_user_lists_only_that_users_keys() -> None:
    store = PersistentKeyStore()
    store.create(name="mine", user_id="user-a")
    store.create(name="theirs", user_id="user-b")
    store.create(name="orphan")

    assert [r.name for r in store.for_user("user-a")] == ["mine"]


def test_record_defaults_stay_backwards_compatible() -> None:
    """`user_id` and `channel` were added later; older call sites pass neither."""
    record = ApiKeyRecord(
        key_id="k",
        key_prefix="sk_live_a",
        key_hash="h",
        name="n",
        plan="free",
        entitlements=["*"],
        credits_limit=250,
    )
    assert record.user_id is None
    assert record.created_at is not None
