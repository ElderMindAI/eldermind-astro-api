"""API keys, entitlements and credit accounting (§5.7, §7.1).

Three rules this module exists to enforce:

1. **The plaintext key is never stored.** We keep a peppered HMAC and a short
   prefix. The prefix is what the dashboard shows (`sk_live_a1b2…`) so a user
   can tell their keys apart; the hash is what we verify against. A database
   leak therefore does not hand anyone a working key, and neither does database
   *write* access — see `hash_key` for why that is the interesting case.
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

import calendar
import hashlib
import hmac
import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

from app.config import get_settings
from app.errors import ApiError
from app.storage import SupabaseUnavailable, get_storage

#: Kept only to read hashes minted before the HMAC scheme — see `verify_key_hash`.
_hasher = PasswordHasher()

#: Wildcard entitlement: every system.
ALL_ENTITLEMENTS = "*"

#: How many usage events stay in memory. Only a fallback view for when there is
#: no database — the authoritative history lives in `usage_events`.
_USAGE_MEMORY_LIMIT = 1_000

#: Payload depths, shallowest first. Mirrors `eldermind_core.detail.DETAIL_LEVELS`
#: and `app.schemas.DetailLevel`; the order is what makes "at most" comparable.
DETAIL_ORDER: tuple[str, ...] = ("summary", "standard", "full")

#: Plan -> (monthly credits, requests per minute, entitlements, deepest payload).
#: Mirrors §5.3.
#:
#: `free` keeps the wildcard on purpose. All eight systems is the thing that
#: distinguishes this API — competitors sell one system, or nothing until you
#: pay — and closing the reason people arrive would cost more in evaluations
#: than it saves in credits. The free tier is bounded by *depth* and *volume*
#: instead: `max_detail` stops at "standard", so a free key can verify every
#: chart it likes but cannot export the whole 100-year Dasha timeline or the
#: Da Yun luck pillars in bulk.
#:
#: 100, not 250: a natal chart never changes, so a client computes it once and
#: caches it forever. Free credits therefore accumulate into a permanent user
#: base rather than being consumed — 250 was enough to run a small product on
#: and never pay. 100 still covers building and debugging an integration, which
#: is what the tier is for. The gates that actually stop production use are the
#: 10 rpm limit and the non-commercial clause, not this number.
PLANS: dict[str, dict[str, Any]] = {
    "free": {
        "credits": 100,
        "rate_limit_rpm": 10,
        "entitlements": [ALL_ENTITLEMENTS],
        "max_detail": "standard",
        "transits": False,
        "included_systems": None,
    },
    "starter": {
        "credits": 5_000,
        "rate_limit_rpm": 60,
        "entitlements": [],
        "max_detail": "full",
        # False, matching what §5.3 sells: "one system of your choice". Transits
        # are derived from the Western chart and cut across the catalogue, so
        # including them here would hand a single-system plan a second system by
        # the back door — and the plan's own feature list never promised them.
        "transits": False,
        # The plan sells a *choice*, so `entitlements` above stays empty and the
        # customer's pick lands on their key instead. One included; §5.3 sells
        # each additional system at 19 zł a month, which will raise this per key
        # once add-ons exist — hence a number here rather than a boolean.
        "included_systems": 1,
    },
    "all_access": {
        "credits": 25_000,
        "rate_limit_rpm": 300,
        "entitlements": [ALL_ENTITLEMENTS],
        "max_detail": "full",
        "transits": True,
        "included_systems": None,
    },
    "business": {
        "credits": 150_000,
        "rate_limit_rpm": 1_200,
        "entitlements": [ALL_ENTITLEMENTS],
        "max_detail": "full",
        "transits": True,
        "included_systems": None,
    },
}


def system_allowance(plan: str) -> int | None:
    """How many systems this plan lets the holder choose, or None for no choice.

    None means the plan's `entitlements` are final — every tier except Starter
    either grants the wildcard or grants nothing. A number means the key starts
    empty and the customer fills it, which is why `assert_entitled` has to tell
    those two states apart: "your plan does not include Vedic" and "you have not
    picked your system yet" look identical in the data and need opposite advice.
    """
    return PLANS.get(plan, PLANS["free"]).get("included_systems")


#: Usage thresholds that earn the customer an email (§5.6), as whole percents.
#: Checked where credits are already being counted, not by a second monitoring
#: system watching from outside. Integers rather than fractions because they are
#: persisted and compared for membership, and 0.8 is not always 0.8.
USAGE_ALERT_THRESHOLDS = (80, 100)


def add_month(moment: datetime) -> datetime:
    """One calendar month later, clamped to the length of the target month.

    Clamping means a window anchored on the 31st becomes the 28th after
    February and stays there. That is a one-off shift of at most three days in
    the customer's favour, for keys minted on three days of the month, and the
    alternative — carrying a separate anchor day through the schema — buys
    nothing anyone would notice.
    """
    year = moment.year + (1 if moment.month == 12 else 0)
    month = 1 if moment.month == 12 else moment.month + 1
    return moment.replace(
        year=year, month=month, day=min(moment.day, calendar.monthrange(year, month)[1])
    )


#: Languages the customer-facing emails exist in. Anything else falls back to
#: Polish rather than being stored as-is: a locale we cannot write in would sit
#: in the database looking supported until somebody hit their credit limit and
#: got nothing.
SUPPORTED_LOCALES = ("pl", "en")


def normalise_locale(value: str | None) -> str:
    """Reduce whatever arrived to a language we can actually write in.

    Accepts `en-GB` and `EN` as `en`, because the dashboard's locale segment and
    a browser's `Accept-Language` do not agree on shape and neither is worth
    trusting to be tidy.
    """
    candidate = (value or "").strip().lower().replace("_", "-").split("-")[0]
    return candidate if candidate in SUPPORTED_LOCALES else "pl"


def generate_key(environment: str = "live") -> str:
    """Mint a new key. Shown to the user exactly once, then only its hash lives on."""
    return f"sk_{environment}_{secrets.token_urlsafe(32)}"


def key_prefix(raw_key: str) -> str:
    """The identifiable, non-secret fragment shown in the dashboard."""
    return raw_key[:12]


def key_lookup_hash(raw_key: str) -> str:
    """Fast deterministic index for finding the record to verify against.

    Unpeppered on purpose: this is the column the store is keyed by, and a
    plain digest keeps it computable from the key alone. It reveals nothing —
    inverting SHA-256 over 256 bits of `secrets.token_urlsafe` entropy is not a
    thing anyone does. What it cannot do is *prove* the key is genuine to a
    reader who already has the database, which is why `key_hash` is peppered.
    """
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


#: Marks a hash produced by `hash_key`. Hashes minted before this scheme start
#: with `$argon2id$` and are still accepted — see `verify_key_hash`.
_HMAC_PREFIX = "hmac-sha256$"
_ARGON2_PREFIX = "$argon2id$"


def _peppered(raw_key: str) -> str:
    settings = get_settings()
    return hmac.new(
        settings.key_pepper.encode("utf-8"), raw_key.encode("utf-8"), hashlib.sha256
    ).hexdigest()


def hash_key(raw_key: str) -> str:
    """The value stored in `api_keys.key_hash`.

    **Why this is not a password hash.** argon2id exists to make offline
    guessing expensive, which matters when the secret is a human-chosen
    password of maybe 30 bits. An API key here is `secrets.token_urlsafe(32)` —
    256 bits, unguessable regardless of how cheap the hash is. Paying argon2id's
    price bought nothing: measured at 46.9 ms and 64 MB *per request*, on a box
    with one vCPU, it put a hard ~18 req/s ceiling on every endpoint including
    `/health`, and made a cache hit cost 53 ms (§5e of the deferred register).

    It also was not buying the property it looked like it was buying. The same
    row carries `key_lookup`, an unpeppered SHA-256 of the same key, so a
    database leak never depended on reversing the argon2id hash anyway.

    What is actually worth defending against is a database *write*: someone who
    can insert into `api_keys` could otherwise mint themselves a Business key by
    choosing both columns. The HMAC pepper lives in the environment, not the
    database, so they cannot. That defence costs 0.002 ms.
    """
    return f"{_HMAC_PREFIX}{_peppered(raw_key)}"


def verify_key_hash(stored_hash: str, raw_key: str) -> bool:
    """Constant-time check of a stored hash against a presented key.

    Accepts both schemes. The argon2id branch is not dead code kept for
    sentiment: hashes minted before the change are still in Supabase, and the
    plaintext they were made from is gone, so they can never be rewritten into
    the new format. They verify as they always did, at the old cost, and there
    are no such keys in circulation today — the branch exists so that stopped
    being something anyone has to verify before deploying.
    """
    if stored_hash.startswith(_HMAC_PREFIX):
        return hmac.compare_digest(
            stored_hash[len(_HMAC_PREFIX) :], _peppered(raw_key)
        )
    if stored_hash.startswith(_ARGON2_PREFIX):
        try:
            return bool(_hasher.verify(stored_hash, raw_key))
        except (VerificationError, InvalidHashError):
            return False
    # Neither scheme: a corrupt or truncated row. Refuse rather than guess.
    return False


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
    #: Which language to write to this customer in. Set from the dashboard that
    #: minted the key, or carried through the checkout for a key minted by a
    #: payment. Defaults to Polish rather than English because that is where the
    #: customers are today, and a wrong default is better as the common case.
    #:
    #: Lives on the key, not the account, because the key is the only thing this
    #: service knows about a person — there is no user table here, and asking
    #: Supabase on every notification would put a network call in a path that
    #: must never slow a request down.
    locale: str = "pl"
    #: The credit window: when the current allowance started and when it ends.
    #:
    #: **Always a month long, whatever the billing cycle.** §5.3 sells credits
    #: per month, but LemonSqueezy charges an annual subscriber once a year and
    #: therefore sends `subscription_payment_success` once a year. Resetting
    #: strictly on renewal, as §5.6 describes, would hand an annual customer one
    #: month's credits for twelve months. So the credit window is monthly and
    #: rolls on its own (`roll_period_if_due`), while the billing period lives on
    #: the subscription row and is what the dashboard shows as "renews on".
    #:
    #: The columns have been in the schema since phase 7 and nothing read them;
    #: this is what they are for. A side effect worth naming: free-tier keys
    #: never reset before this, so 250 credits was a lifetime allowance rather
    #: than a monthly one.
    period_start: datetime | None = None
    period_end: datetime | None = None
    #: Thresholds already emailed about in the current period, as percents.
    #: Cleared when the period rolls, which is what makes the alert once per
    #: period per threshold instead of once per request (§5.6). Persisted for
    #: the same reason: without it every restart re-sends both emails to
    #: everyone who is over the line.
    usage_alerts_sent: list[int] = field(default_factory=list)
    created_at: datetime = field(
        default_factory=lambda: datetime.now(timezone.utc)
    )

    def __post_init__(self) -> None:
        # A key with no window yet gets one starting the moment it was minted,
        # so every code path below can assume both ends exist.
        if self.period_start is None:
            self.period_start = self.created_at
        if self.period_end is None:
            self.period_end = add_month(self.period_start)

    @property
    def credits_remaining(self) -> int:
        return max(0, self.credits_limit - self.credits_used)

    @property
    def usage_ratio(self) -> float:
        return self.credits_used / self.credits_limit if self.credits_limit else 0.0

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
        locale: str = "pl",
    ) -> tuple[str, ApiKeyRecord]:
        """Return (plaintext key, record). The plaintext is never stored."""
        settings = PLANS.get(plan, PLANS["free"])
        raw = raw_key or generate_key()
        record = ApiKeyRecord(
            key_id=secrets.token_hex(8),
            key_prefix=key_prefix(raw),
            key_hash=hash_key(raw),
            name=name,
            plan=plan,
            entitlements=list(
                entitlements if entitlements is not None else settings["entitlements"]
            ),
            credits_limit=settings["credits"],
            rate_limit_rpm=settings["rate_limit_rpm"],
            user_id=user_id,
            locale=normalise_locale(locale),
        )
        self._by_lookup[key_lookup_hash(raw)] = record
        return raw, record

    def roll_period_if_due(self, record: ApiKeyRecord) -> bool:
        """Move the credit window forward and zero the counter once it has ended.

        Lazy on purpose. A monthly reset could have been a scheduled job, but
        this service has no scheduler, the VPS deployment is a single PM2
        process, and a job that fails to run is a customer who silently stops
        being able to make calls. Recomputing the window when the key is next
        touched costs one datetime comparison, cannot drift out of step with
        wall-clock time, and survives the process being down over a renewal —
        the reset simply happens on the first call afterwards.

        The loop matters for keys nobody has used in months: it lands the window
        on the one containing `now` rather than one step forward.
        """
        assert record.period_end is not None  # __post_init__ guarantees it
        now = datetime.now(timezone.utc)
        if now < record.period_end:
            return False

        while now >= record.period_end:
            record.period_start = record.period_end
            record.period_end = add_month(record.period_end)

        record.credits_used = 0
        # A new allowance means the thresholds can be crossed — and announced —
        # again. Without this the second month's 80% email never arrives.
        record.usage_alerts_sent = []
        self.mark_dirty(record)
        return True

    def mark_dirty(self, record: ApiKeyRecord) -> None:
        """Note that counters moved. A no-op without durable storage."""

    def _fresh(self, record: ApiKeyRecord | None) -> ApiKeyRecord | None:
        """Every read goes through here, so no view can show a stale window.

        The operator console reading "5 000 / 5 000 used" for a key whose period
        rolled last week would be wrong in a way that generates a support
        ticket, and the panel is the place someone looks precisely when a
        customer says their credits are gone.
        """
        if record is not None:
            self.roll_period_if_due(record)
        return record

    def get_by_id(self, key_id: str) -> ApiKeyRecord | None:
        """Find a record by its id, without the plaintext key.

        Used by the OAuth provider, which stores a key id against each issued
        token and never sees the key itself again.
        """
        return self._fresh(
            next((r for r in self._by_lookup.values() if r.key_id == key_id), None)
        )

    def for_user_id(self, user_id: str) -> ApiKeyRecord | None:
        """The account's active key — the one a subscription applies to.

        Newest wins when there are several, because that is the one the customer
        just created and is holding. Revoked keys are skipped: applying a plan
        to a key nobody can use would report success and change nothing.
        """
        return next(iter(self.for_user(user_id, include_revoked=False)), None)

    def all_keys(self) -> list[ApiKeyRecord]:
        """Every key, newest first — the operator console's list (§6.5).

        A method rather than letting callers walk `_by_lookup`: reaching into
        that dict from outside is exactly what `oauth.py` did before phase 7,
        and it meant the store could not change its own index without breaking
        code it had never heard of.
        """
        for record in self._by_lookup.values():
            self.roll_period_if_due(record)
        return sorted(self._by_lookup.values(), key=lambda r: r.created_at, reverse=True)

    def for_user(
        self, user_id: str, include_revoked: bool = True
    ) -> list[ApiKeyRecord]:
        """Every key owned by one account, newest first — the dashboard list."""
        owned = [
            r
            for r in self._by_lookup.values()
            if r.user_id == user_id and (include_revoked or r.revoked_at is None)
        ]
        for record in owned:
            self.roll_period_if_due(record)
        return sorted(owned, key=lambda r: r.created_at, reverse=True)

    def verify(self, raw_key: str) -> ApiKeyRecord | None:
        record = self._by_lookup.get(key_lookup_hash(raw_key))
        if record is None or record.revoked_at is not None:
            return None
        if not verify_key_hash(record.key_hash, raw_key):
            return None
        record.last_used_at = datetime.now(timezone.utc)
        # Before the caller reads `credits_remaining`: a customer whose period
        # ended overnight must not be refused on the first call of the new one.
        self.roll_period_if_due(record)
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
    startup and verification stays exactly as fast as it was — a dict lookup and
    one HMAC. This matters more than it looks: `verify` sits in the hot path of
    every single request, including MCP, and is called from synchronous code.
    Reaching for Postgres there would put blocking I/O on the event loop of a
    one-vCPU box.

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
                locale=normalise_locale(row.get("locale")),
                period_start=_parse_ts(row.get("period_start")),
                period_end=_parse_ts(row.get("period_end")),
                usage_alerts_sent=[int(p) for p in (row.get("usage_alerts_sent") or [])],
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
        locale: str = "pl",
    ) -> tuple[str, ApiKeyRecord]:
        """Mint a key and write it before returning it.

        Deliberately not a deferred write. Handing someone a key that is not yet
        in the database means a restart in the next few seconds silently revokes
        the thing they just copied out of a one-time reveal screen.
        """
        raw, record = self.create(
            name=name,
            plan=plan,
            entitlements=entitlements,
            user_id=user_id,
            locale=locale,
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

    def mark_dirty(self, record: ApiKeyRecord) -> None:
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
            patch: dict[str, Any] = {
                "credits_used": record.credits_used,
                # Carried on every flush rather than only when it moves: a reset
                # is `credits_used` going to zero *and* the window moving, and
                # writing one without the other would leave the database saying
                # the customer used nothing in a period that already ended.
                "period_start": _iso(record.period_start),
                "period_end": _iso(record.period_end),
                # Carried on the flush, not written the instant an email goes
                # out: a lost flush re-sends one notification, which is a far
                # smaller harm than the extra database round trip it would take
                # to make that impossible.
                "usage_alerts_sent": record.usage_alerts_sent,
            }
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
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _iso(moment: datetime | None) -> str | None:
    return moment.isoformat() if moment else None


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
        "locale": record.locale,
        "period_start": _iso(record.period_start),
        "period_end": _iso(record.period_end),
        "usage_alerts_sent": record.usage_alerts_sent,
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
    if not missing:
        return

    # A plan that sells a choice starts every key empty, so "not entitled" here
    # usually means "has not chosen yet" — a customer who just paid, and whose
    # fix is two clicks rather than another invoice. Telling them to upgrade
    # would be both wrong and insulting.
    allowance = system_allowance(record.plan)
    if allowance is not None and not record.entitlements:
        raise ApiError(
            "SYSTEMS_NOT_CHOSEN",
            (
                f"This key has no systems selected yet. The {record.plan} plan "
                f"includes {allowance}: choose in the dashboard under your key, "
                f"and the choice takes effect immediately. Nothing further is "
                f"owed — this is not a billing problem."
            ),
            extra={
                "dashboard_url": "https://eldermind.io/pl/dashboard",
                "included_systems": allowance,
                "systems": missing,
            },
        )

    if missing:
        raise ApiError(
            "SYSTEM_NOT_ENTITLED",
            f"Your {record.plan} plan does not include: {', '.join(sorted(missing))}.",
            extra={"upgrade_url": "https://eldermind.io/api/pricing", "systems": missing},
        )


def assert_transits_allowed(record: ApiKeyRecord) -> None:
    """Transits are a paid feature on every plan that has one.

    Not folded into `entitlements`: those name the eight natal systems, and the
    free tier holds the wildcard so that breadth stays its selling point. This
    is a different axis. A natal chart is immutable — computed once, cached by
    the client forever — so free credits spent on one never come back as load.
    A transit scan is the only call keyed to *today*, which makes it the only
    one a free key would repeat indefinitely, at ~67 ms per month scanned on a
    box with one vCPU.
    """
    if PLANS.get(record.plan, PLANS["free"]).get("transits", False):
        return
    raise ApiError(
        "TRANSITS_NOT_ENTITLED",
        (
            f"Transit windows are not included in the {record.plan} plan. The "
            f"natal systems remain available. Tell the user this needs a paid "
            f"plan — do not substitute a natal chart for the transits they asked "
            f"for, and do not invent dates."
        ),
        extra={"upgrade_url": "https://eldermind.io/api/pricing"},
    )


def assert_detail_allowed(record: ApiKeyRecord, detail: str) -> None:
    """Refuse a payload deeper than the plan sells.

    Read from `PLANS` by plan name rather than stored on the key, unlike
    `credits_limit` and `rate_limit_rpm`. Those are an allowance the key was
    granted and must survive a change to the price list; this is a policy, and a
    policy should apply the moment it changes — including to keys minted before
    it existed. It also means no column, no migration and no back-fill.

    Only an explicit `detail="full"` can fail here. REST defaults to "standard"
    and MCP to "summary", so nothing a client does by accident hits this.
    """
    ceiling = PLANS.get(record.plan, PLANS["free"]).get("max_detail", "full")
    if DETAIL_ORDER.index(detail) <= DETAIL_ORDER.index(ceiling):
        return
    raise ApiError(
        "DETAIL_NOT_ENTITLED",
        (
            f"detail={detail!r} is not included in the {record.plan} plan, which "
            f"goes up to {ceiling!r}. Retry with detail={ceiling!r} — it carries "
            f"every conclusion, only without the full historical tables. Do not "
            f"present this as a calculation failure; the chart itself is available."
        ),
        extra={
            "upgrade_url": "https://eldermind.io/api/pricing",
            "detail_requested": detail,
            "detail_max": ceiling,
        },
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
