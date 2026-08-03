"""API keys, entitlements and credit accounting (§5.7, §7.1).

Three rules this module exists to enforce:

1. **The plaintext key is never stored.** We keep an argon2id hash and a short
   prefix. The prefix is what the dashboard shows (`sk_live_a1b2…`) so a user
   can tell their keys apart; the hash is what we verify against. A database
   leak therefore does not hand anyone a working key.
2. **Entitlements are checked before credits.** A Starter customer who bought
   Human Design must get a 403 explaining what to upgrade, not a 402 saying they
   ran out of credits — those are different problems with different fixes.
3. **Credits are counted in Redis, not Postgres.** `INCRBY` is atomic and fast;
   the request does not block on a database write. Usage events are drained to
   Postgres asynchronously (§5.7).

The store is an interface with an in-memory implementation. Supabase replaces it
in phase 8 without touching a single route.
"""

from __future__ import annotations

import hashlib
import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError

from app.config import get_settings
from app.errors import ApiError
from app.storage import SupabaseUnavailable, get_storage

_hasher = PasswordHasher()

#: Wildcard entitlement: every system.
ALL_ENTITLEMENTS = "*"

#: How many usage events stay in memory. Only a fallback view for when there is
#: no database — the authoritative history lives in `usage_events`.
_USAGE_MEMORY_LIMIT = 1_000

#: Plan -> (monthly credits, requests per minute, entitlements). Mirrors §5.3.
PLANS: dict[str, dict[str, Any]] = {
    "free": {"credits": 250, "rate_limit_rpm": 10, "entitlements": [ALL_ENTITLEMENTS]},
    "starter": {"credits": 5_000, "rate_limit_rpm": 60, "entitlements": []},
    "all_access": {"credits": 25_000, "rate_limit_rpm": 300, "entitlements": [ALL_ENTITLEMENTS]},
    "business": {"credits": 150_000, "rate_limit_rpm": 1_200, "entitlements": [ALL_ENTITLEMENTS]},
}


def generate_key(environment: str = "live") -> str:
    """Mint a new key. Shown to the user exactly once, then only its hash lives on."""
    return f"sk_{environment}_{secrets.token_urlsafe(32)}"


def key_prefix(raw_key: str) -> str:
    """The identifiable, non-secret fragment shown in the dashboard."""
    return raw_key[:12]


def key_lookup_hash(raw_key: str) -> str:
    """Fast deterministic index for finding the record to verify against.

    argon2id is deliberately slow, so it cannot also serve as a lookup key —
    verifying against every row would take seconds. SHA-256 finds the candidate
    row; argon2id then decides whether the key is genuine.
    """
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


@dataclass
class ApiKeyRecord:
    key_id: str
    key_prefix: str
    key_hash: str
    name: str
    plan: str
    entitlements: list[str]
    credits_limit: int
    credits_used: int = 0
    rate_limit_rpm: int = 10
    revoked_at: datetime | None = None
    last_used_at: datetime | None = None
    #: Owning Supabase Auth account. None for keys minted by the operator
    #: console before they are handed to anyone (§6.5).
    user_id: str | None = None
    created_at: datetime = field(
        default_factory=lambda: datetime.now(timezone.utc)
    )

    @property
    def credits_remaining(self) -> int:
        return max(0, self.credits_limit - self.credits_used)

    def allows(self, system: str) -> bool:
        return ALL_ENTITLEMENTS in self.entitlements or system in self.entitlements


@dataclass
class UsageEvent:
    """Metrics only — never birth data, never a name (§7.2)."""

    api_key_id: str
    endpoint: str
    system: str | None
    credits: int
    cached: bool
    duration_ms: int
    status_code: int
    request_id: str
    #: 'rest' or 'mcp'. The share of traffic arriving over MCP is the single
    #: number that decides whether to invest in MCP directories or in SEO for
    #: the REST API (§6.5), so it has to be recorded, not inferred later.
    channel: str = "rest"
    created_at: datetime = field(
        default_factory=lambda: datetime.now(timezone.utc)
    )


class KeyStore:
    """In-memory key store. Swapped for Supabase in phase 8.

    Deliberately not persistent: everything here is per-process, which is fine
    for development and tests and is exactly why `Settings.validate_production`
    refuses to start production without Redis.
    """

    def __init__(self) -> None:
        self._by_lookup: dict[str, ApiKeyRecord] = {}
        self.usage_events: list[UsageEvent] = []
        self._rate_window: dict[str, list[float]] = {}

    def create(
        self,
        name: str = "default",
        plan: str = "free",
        entitlements: list[str] | None = None,
        raw_key: str | None = None,
        user_id: str | None = None,
    ) -> tuple[str, ApiKeyRecord]:
        """Return (plaintext key, record). The plaintext is never stored."""
        settings = PLANS.get(plan, PLANS["free"])
        raw = raw_key or generate_key()
        record = ApiKeyRecord(
            key_id=secrets.token_hex(8),
            key_prefix=key_prefix(raw),
            key_hash=_hasher.hash(raw),
            name=name,
            plan=plan,
            entitlements=list(
                entitlements if entitlements is not None else settings["entitlements"]
            ),
            credits_limit=settings["credits"],
            rate_limit_rpm=settings["rate_limit_rpm"],
            user_id=user_id,
        )
        self._by_lookup[key_lookup_hash(raw)] = record
        return raw, record

    def get_by_id(self, key_id: str) -> ApiKeyRecord | None:
        """Find a record by its id, without the plaintext key.

        Used by the OAuth provider, which stores a key id against each issued
        token and never sees the key itself again.
        """
        return next(
            (r for r in self._by_lookup.values() if r.key_id == key_id), None
        )

    def all_keys(self) -> list[ApiKeyRecord]:
        """Every key, newest first — the operator console's list (§6.5).

        A method rather than letting callers walk `_by_lookup`: reaching into
        that dict from outside is exactly what `oauth.py` did before phase 7,
        and it meant the store could not change its own index without breaking
        code it had never heard of.
        """
        return sorted(self._by_lookup.values(), key=lambda r: r.created_at, reverse=True)

    def for_user(self, user_id: str) -> list[ApiKeyRecord]:
        """Every key owned by one account, newest first — the dashboard list."""
        return sorted(
            (r for r in self._by_lookup.values() if r.user_id == user_id),
            key=lambda r: r.created_at,
            reverse=True,
        )

    def verify(self, raw_key: str) -> ApiKeyRecord | None:
        record = self._by_lookup.get(key_lookup_hash(raw_key))
        if record is None or record.revoked_at is not None:
            return None
        try:
            _hasher.verify(record.key_hash, raw_key)
        except VerifyMismatchError:
            return None
        record.last_used_at = datetime.now(timezone.utc)
        return record

    def revoke(self, raw_key: str) -> bool:
        record = self._by_lookup.get(key_lookup_hash(raw_key))
        if record is None:
            return False
        return self.revoke_record(record)

    def revoke_by_id(self, key_id: str) -> bool:
        """Revoke without the plaintext.

        This is the path the dashboard and the operator console take: nobody
        holds the key any more, by design — it was shown once and never stored.
        Revoking therefore has to work from the id alone.
        """
        record = self.get_by_id(key_id)
        if record is None:
            return False
        return self.revoke_record(record)

    def revoke_record(self, record: ApiKeyRecord) -> bool:
        """Single place where revocation actually happens, so the persistent
        subclass has one method to write through instead of two."""
        if record.revoked_at is not None:
            return False
        record.revoked_at = datetime.now(timezone.utc)
        return True

    def charge(self, record: ApiKeyRecord, credits: int) -> None:
        record.credits_used += credits

    def record_usage(self, event: UsageEvent) -> None:
        self.usage_events.append(event)
        # A long-running process would otherwise grow this list forever. The
        # durable copy is in Postgres; what is kept here is only the recent
        # window `/v1/meta/usage` reads when there is no database.
        if len(self.usage_events) > _USAGE_MEMORY_LIMIT:
            del self.usage_events[:-_USAGE_MEMORY_LIMIT]

    def check_rate_limit(self, record: ApiKeyRecord) -> None:
        """Sliding one-minute window, per key.

        Raises:
            ApiError: `RATE_LIMITED`, with `Retry-After` so a well-behaved
                client backs off instead of hammering.
        """
        now = time.monotonic()
        window = [t for t in self._rate_window.get(record.key_id, []) if now - t < 60.0]
        if len(window) >= record.rate_limit_rpm:
            self._rate_window[record.key_id] = window
            retry_after = max(1, int(60 - (now - window[0])))
            raise ApiError(
                "RATE_LIMITED",
                f"Rate limit of {record.rate_limit_rpm} requests per minute exceeded.",
                extra={"retry_after_seconds": retry_after},
                headers={"Retry-After": str(retry_after)},
            )
        window.append(now)
        self._rate_window[record.key_id] = window


class PersistentKeyStore(KeyStore):
    """`KeyStore` whose contents survive a restart, backed by Supabase.

    **Reads never touch the network.** Every key is loaded into memory once at
    startup and verification stays exactly as fast as it was — a hash lookup and
    one argon2id check. This matters more than it looks: `verify` sits in the
    hot path of every single request, including MCP, and is called from
    synchronous code. Reaching for Postgres there would put blocking I/O on the
    event loop of a one-vCPU box.

    **Writes are deferred, and always in the customer's favour.** A credit
    charge lands in memory immediately and is written a few seconds later.
    A hard crash therefore loses charges, never invents them — the failure mode
    is us undercharging, which is the correct direction for that risk. Minting
    and revoking are the exceptions: those are rare and consequential, so they
    are written before the caller is told they succeeded.

    **One process.** Because the in-memory map is authoritative for reads, a
    second replica would not see keys minted by the first. That is fine for the
    deployment this is built for (single PM2 process, §2.5) and is the thing to
    fix first if a second replica is ever added.
    """

    def __init__(self) -> None:
        super().__init__()
        #: Records whose counters moved since the last flush.
        self._dirty: set[str] = set()
        #: Usage events not yet written.
        self._pending_events: list[UsageEvent] = []

    # --- Loading --------------------------------------------------------

    async def load(self) -> int:
        """Pull every key into memory. Called once, at startup."""
        storage = get_storage()
        if storage is None:
            return 0
        rows = await storage.select("api_keys", {"select": "*"})
        for row in rows:
            record = ApiKeyRecord(
                key_id=row["key_id"],
                key_prefix=row["key_prefix"],
                key_hash=row["key_hash"],
                name=row["name"],
                plan=row["plan"],
                entitlements=list(row.get("entitlements") or []),
                credits_limit=row["credits_limit"],
                credits_used=row["credits_used"],
                rate_limit_rpm=row["rate_limit_rpm"],
                revoked_at=_parse_ts(row.get("revoked_at")),
                last_used_at=_parse_ts(row.get("last_used_at")),
                user_id=row.get("user_id"),
                created_at=_parse_ts(row.get("created_at")) or datetime.now(timezone.utc),
            )
            self._by_lookup[row["key_lookup"]] = record
        return len(rows)

    # --- Mutations ------------------------------------------------------

    async def create_persistent(
        self,
        name: str = "default",
        plan: str = "free",
        entitlements: list[str] | None = None,
        user_id: str | None = None,
    ) -> tuple[str, ApiKeyRecord]:
        """Mint a key and write it before returning it.

        Deliberately not a deferred write. Handing someone a key that is not yet
        in the database means a restart in the next few seconds silently revokes
        the thing they just copied out of a one-time reveal screen.
        """
        raw, record = self.create(
            name=name, plan=plan, entitlements=entitlements, user_id=user_id
        )
        storage = get_storage()
        if storage is None:
            raise SupabaseUnavailable(
                "Cannot mint a key without durable storage: it would disappear "
                "on the next restart."
            )
        try:
            await storage.insert("api_keys", [_row_for(record, key_lookup_hash(raw))])
        except Exception:
            # Do not leave a working key in memory that no database knows about.
            self._by_lookup.pop(key_lookup_hash(raw), None)
            raise
        return raw, record

    async def revoke_persistent(self, key_id: str) -> bool:
        """Revoke and write it through before reporting success.

        Revocation is a security action. Reporting it done while it is still
        sitting in a buffer would be a lie with consequences.
        """
        if not self.revoke_by_id(key_id):
            return False
        storage = get_storage()
        if storage is not None:
            record = self.get_by_id(key_id)
            assert record is not None and record.revoked_at is not None
            await storage.update(
                "api_keys",
                {"key_id": f"eq.{key_id}"},
                {"revoked_at": record.revoked_at.isoformat()},
            )
        return True

    async def persist_fields(self, key_id: str, fields: dict[str, Any]) -> None:
        """Write named columns immediately instead of at the next flush.

        For operator edits: a plan change or an emergency credit grant is rare
        and consequential, and one lost to a restart resurfaces later as a
        billing complaint nobody can explain. Same reasoning as minting and
        revoking, and the opposite of credit counters, which are frequent,
        cheap and safe to lose a few seconds of.
        """
        storage = get_storage()
        if storage is None or not fields:
            return
        await storage.update("api_keys", {"key_id": f"eq.{key_id}"}, fields)

    def charge(self, record: ApiKeyRecord, credits: int) -> None:
        super().charge(record, credits)
        self._dirty.add(record.key_id)

    def verify(self, raw_key: str) -> ApiKeyRecord | None:
        record = super().verify(raw_key)
        if record is not None:
            self._dirty.add(record.key_id)
        return record

    def record_usage(self, event: UsageEvent) -> None:
        super().record_usage(event)
        self._pending_events.append(event)

    # --- Flushing -------------------------------------------------------

    async def flush(self) -> None:
        """Write buffered counters and events. Safe to call when idle."""
        storage = get_storage()
        if storage is None:
            return

        events, self._pending_events = self._pending_events, []
        dirty, self._dirty = self._dirty, set()

        for key_id in dirty:
            record = self.get_by_id(key_id)
            if record is None:
                continue
            patch: dict[str, Any] = {"credits_used": record.credits_used}
            if record.last_used_at is not None:
                patch["last_used_at"] = record.last_used_at.isoformat()
            await storage.update("api_keys", {"key_id": f"eq.{key_id}"}, patch)

        if events:
            await storage.insert(
                "usage_events",
                [
                    {
                        "api_key_id": e.api_key_id,
                        "endpoint": e.endpoint,
                        "system": e.system,
                        "channel": e.channel,
                        "credits": e.credits,
                        "cached": e.cached,
                        "duration_ms": e.duration_ms,
                        "status_code": e.status_code,
                        "request_id": e.request_id,
                        "created_at": e.created_at.isoformat(),
                    }
                    for e in events
                ],
            )


def _parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _row_for(record: ApiKeyRecord, key_lookup: str) -> dict[str, Any]:
    return {
        "key_id": record.key_id,
        "user_id": record.user_id,
        "key_prefix": record.key_prefix,
        "key_hash": record.key_hash,
        "key_lookup": key_lookup,
        "name": record.name,
        "plan": record.plan,
        "entitlements": record.entitlements,
        "credits_limit": record.credits_limit,
        "credits_used": record.credits_used,
        "rate_limit_rpm": record.rate_limit_rpm,
        "created_at": record.created_at.isoformat(),
    }


_store: KeyStore | None = None


def get_store() -> KeyStore:
    """Singleton store, seeded with the development key outside production.

    Which implementation you get depends only on whether Supabase is
    configured, so tests and local runs keep the exact in-memory behaviour they
    had before persistence existed.
    """
    global _store
    if _store is None:
        settings = get_settings()
        _store = PersistentKeyStore() if get_storage() is not None else KeyStore()
        if not settings.is_production:
            _store.create(
                name="development",
                plan="all_access",
                raw_key=settings.dev_api_key,
            )
    return _store


def reset_store() -> None:
    """Drop the singleton. For tests."""
    global _store
    _store = None


def assert_entitled(record: ApiKeyRecord, systems: list[str]) -> None:
    """Entitlements before credits — the two failures need different answers."""
    missing = [system for system in systems if not record.allows(system)]
    if missing:
        raise ApiError(
            "SYSTEM_NOT_ENTITLED",
            f"Your {record.plan} plan does not include: {', '.join(sorted(missing))}.",
            extra={"upgrade_url": "https://eldermind.io/api/pricing", "systems": missing},
        )


def assert_has_credits(record: ApiKeyRecord, credits: int) -> None:
    if record.credits_remaining < credits:
        raise ApiError(
            "INSUFFICIENT_CREDITS",
            (
                f"This request costs {credits} credits and {record.credits_remaining} "
                f"remain. Tell the user their quota is exhausted and point them at "
                f"the pricing page — do not invent a result."
            ),
            extra={
                "upgrade_url": "https://eldermind.io/api/pricing",
                "credits_required": credits,
                "credits_remaining": record.credits_remaining,
            },
        )
