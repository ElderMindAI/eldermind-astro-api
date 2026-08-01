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

_hasher = PasswordHasher()

#: Wildcard entitlement: every system.
ALL_ENTITLEMENTS = "*"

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
        )
        self._by_lookup[key_lookup_hash(raw)] = record
        return raw, record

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
        record.revoked_at = datetime.now(timezone.utc)
        return True

    def charge(self, record: ApiKeyRecord, credits: int) -> None:
        record.credits_used += credits

    def record_usage(self, event: UsageEvent) -> None:
        self.usage_events.append(event)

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


_store: KeyStore | None = None


def get_store() -> KeyStore:
    """Singleton store, seeded with the development key outside production."""
    global _store
    if _store is None:
        _store = KeyStore()
        settings = get_settings()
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
