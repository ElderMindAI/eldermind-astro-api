"""Administrative endpoints behind the Next.js panels (§6.3, §6.5).

**Why these exist at all.** The key database belongs to this service, and this
service is what enforces the rules attached to it — argon2id hashing, plan
limits, entitlements, revoking OAuth tokens along with the key. If the Next.js
panels wrote to those tables directly there would be two implementations of the
same rules, drifting apart. That is the exact mistake avoided by extracting
`eldermind-core`, and it would be a shame to make it one layer up.

**Who is trusted, and with what.** The caller is the Next.js server, holding a
credential no browser ever sees. It has already verified the customer's Supabase
session and tells us which account it is acting for. This service does not
re-authenticate the human; it enforces that whatever `user_id` arrives is the
only account the response can touch — so a bug in the panel leaks nothing across
accounts, it just fails.

**Two panels, one credential, two prefixes.** `/admin/keys` and `/admin/usage`
serve the *customer* dashboard and are scoped to one account, always. Everything
under `/admin/console/*` serves the *operator* console (§6.5) and deliberately is
not: the operator's job is to see every key and every call. Keeping them in
separate prefixes means the ownership check can never be forgotten on a customer
route by copying an operator one — the two read differently at the call site.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, Path, Query, Request

from eldermind_core import ENGINE_VERSION
from eldermind_core.profile import ALL_SYSTEMS

from app.auth import (
    PLANS,
    ApiKeyRecord,
    PersistentKeyStore,
    get_store,
    system_allowance,
)
from app.config import get_settings
from app.errors import ApiError
from app.health import THRESHOLDS, process_uptime_seconds, read_system_health
from app.oauth import get_provider
from app.storage import get_storage
from app.subscriptions import (
    BILLING_CYCLES,
    GRACE_PERIOD_DAYS,
    SubscriptionRecord,
    apply_subscription_event,
    configured_variants,
    get_subscription_store,
    parse_timestamp,
    subscriptions_enabled,
    variant_for,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin", tags=["admin"], include_in_schema=False)


async def require_admin(request: Request) -> None:
    """Authenticate the panel, not a person.

    Uses a constant-time comparison because this credential is long-lived and
    guessed at leisure by anyone who finds the endpoint.
    """
    from secrets import compare_digest

    from app.config import get_settings

    configured = get_settings().admin_api_key
    if not configured:
        raise ApiError(
            "INVALID_API_KEY",
            "Administrative endpoints are disabled: no admin key is configured.",
        )

    header = request.headers.get("Authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not compare_digest(token.strip(), configured):
        raise ApiError("INVALID_API_KEY", "Not a valid administrative credential.")


Admin = Annotated[None, Depends(require_admin)]


def _public(record: ApiKeyRecord) -> dict[str, Any]:
    """Everything the panel may show. Never the hash, never the plaintext."""
    return {
        "key_id": record.key_id,
        "key_prefix": record.key_prefix,
        "name": record.name,
        "plan": record.plan,
        "entitlements": record.entitlements,
        # How many systems this key's plan lets the holder pick, null when the
        # plan grants a fixed set. Sent so the dashboard does not have to keep
        # its own copy of the plan table — a copy that would drift the first
        # time an allowance changed here and nowhere else.
        "included_systems": system_allowance(record.plan),
        "credits_limit": record.credits_limit,
        "credits_used": record.credits_used,
        "credits_remaining": record.credits_remaining,
        "rate_limit_rpm": record.rate_limit_rpm,
        "locale": record.locale,
        # The monthly credit window. Distinct from the billing period, which
        # lives on the subscription: an annual customer is billed once a year
        # and still gets credits every month (§5.6, see `ApiKeyRecord`).
        "period_start": record.period_start.isoformat() if record.period_start else None,
        "period_end": record.period_end.isoformat() if record.period_end else None,
        "revoked_at": record.revoked_at.isoformat() if record.revoked_at else None,
        "last_used_at": record.last_used_at.isoformat() if record.last_used_at else None,
        "created_at": record.created_at.isoformat(),
    }


@router.get("/keys", summary="Keys owned by one account")
async def list_keys(_: Admin, user_id: str = Query(...)) -> dict[str, Any]:
    return {"keys": [_public(r) for r in get_store().for_user(user_id)]}


@router.post("/keys", status_code=201, summary="Mint a key")
async def create_key(
    _: Admin,
    user_id: Annotated[str, Body(embed=True)],
    name: Annotated[str, Body(embed=True)] = "default",
    plan: Annotated[str, Body(embed=True)] = "free",
    # Which language to write to this customer in. Comes from the `[locale]`
    # segment of the dashboard that minted the key — the one place that knows
    # what language the customer chose to read the panel in.
    locale: Annotated[str, Body(embed=True)] = "pl",
) -> dict[str, Any]:
    """Mint a key and return the plaintext — the only time it ever exists.

    The response carries `key` exactly once. Nothing stores it, so a customer who
    loses it mints a new one; there is no recovery path by design.
    """
    if plan not in PLANS:
        raise ApiError(
            "INVALID_REQUEST",
            f"Unknown plan {plan!r}. Expected one of: {', '.join(sorted(PLANS))}.",
            field="plan",
        )

    store = get_store()
    if not isinstance(store, PersistentKeyStore):
        raise ApiError(
            "CALCULATION_ERROR",
            "Refusing to mint a key without durable storage: it would stop "
            "working at the next restart.",
        )

    raw, record = await store.create_persistent(
        name=name, plan=plan, user_id=user_id, locale=locale
    )
    return {"key": raw, **_public(record)}


@router.patch("/keys/{key_id}/systems", summary="Choose which systems a key covers")
async def choose_key_systems(
    _: Admin,
    key_id: Annotated[str, Path()],
    user_id: Annotated[str, Body(embed=True)],
    systems: Annotated[list[str], Body(embed=True)],
) -> dict[str, Any]:
    """Set the systems a Starter key covers, for the customer who owns it.

    Separate from the operator's `PATCH /console/keys/{key_id}`, which can set
    any entitlement on any key and demands a written reason. This one is the
    customer acting on their own key inside what they already bought, so it
    needs no reason — but it does need the two limits the operator route
    deliberately does not have: the account must own the key, and the choice
    cannot exceed what the plan includes.

    Re-choosing is allowed and immediate. A customer who picked BaZi in January
    and needs Vedic in March would otherwise have to cancel and resubscribe, and
    the plan is sold as "one system of your choice", not "one system, once".
    """
    store = get_store()
    record = store.get_by_id(key_id)
    if record is None or record.user_id != user_id:
        # Same wording as the revoke route: a key on another account and a key
        # that never existed must be indistinguishable from outside.
        raise ApiError("UNKNOWN_KNOWLEDGE_KEY", "No such key on this account.")

    allowance = system_allowance(record.plan)
    if allowance is None:
        raise ApiError(
            "INVALID_REQUEST",
            (
                f"The {record.plan} plan does not work by selection — it already "
                f"grants what it grants. Nothing to choose here."
            ),
            field="systems",
        )

    # Order and repetition are not part of the choice; the set is.
    chosen = sorted(set(systems))

    unknown = [system for system in chosen if system not in ALL_SYSTEMS]
    if unknown:
        raise ApiError(
            "INVALID_REQUEST",
            (
                f"Unknown system(s): {', '.join(unknown)}. Expected any of: "
                f"{', '.join(sorted(ALL_SYSTEMS))}."
            ),
            field="systems",
        )

    if len(chosen) > allowance:
        raise ApiError(
            "INVALID_REQUEST",
            (
                f"The {record.plan} plan includes {allowance} system(s) and "
                f"{len(chosen)} were selected. Additional systems are sold as "
                f"add-ons; this endpoint cannot grant them."
            ),
            field="systems",
        )

    record.entitlements = chosen
    changes = {"entitlements": chosen}

    logger.info("Klient wybral systemy dla klucza %s: %s", key_id, chosen)

    # Written immediately rather than at the next flush, for the same reason a
    # plan change is: losing this to a restart looks to the customer like the
    # key silently reverting to answering 403.
    if isinstance(store, PersistentKeyStore):
        await store.persist_fields(key_id, changes)

    return {"key": _public(record), "included_systems": allowance}


@router.delete("/keys/{key_id}", summary="Revoke a key")
async def revoke_key(
    _: Admin,
    key_id: Annotated[str, Path()],
    user_id: str = Query(...),
) -> dict[str, Any]:
    """Revoke, and refuse to touch a key the caller does not own.

    The ownership check is what keeps a panel bug from becoming a cross-account
    incident: the worst case is a customer failing to revoke their own key, not
    succeeding in revoking somebody else's.
    """
    store = get_store()
    record = store.get_by_id(key_id)
    if record is None or record.user_id != user_id:
        raise ApiError("UNKNOWN_KNOWLEDGE_KEY", "No such key on this account.")

    if isinstance(store, PersistentKeyStore):
        revoked = await store.revoke_persistent(key_id)
    else:
        revoked = store.revoke_by_id(key_id)

    # Revoking the key also invalidates every OAuth token issued against it —
    # that already happens in the provider, which resolves tokens through the
    # store on every call.
    return {"revoked": revoked, "key_id": key_id}


@router.get("/subscriptions", summary="One account's subscription and what it can buy")
async def account_subscription(_: Admin, user_id: str = Query(...)) -> dict[str, Any]:
    """What the customer dashboard needs to draw the billing card (§6.3).

    **Nothing here assumes a subscription exists.** Today nobody has one, so the
    shape that has to be right is the empty one: `subscription: null` plus the
    list of what could be bought. A panel that only works for paying customers
    would be untestable until the first payment, which is the wrong order.
    """
    subscription = get_subscription_store().for_user(user_id)
    return {
        "enabled": subscriptions_enabled(),
        "subscription": _subscription_public(subscription),
        "available": _purchasable_plans(),
        "grace_period_days": GRACE_PERIOD_DAYS,
    }


def _purchasable_plans() -> list[dict[str, Any]]:
    """Plans with a configured variant, so the dashboard offers only what the
    store can actually sell. Empty until the variants are configured — which is
    exactly how the panel knows to say "not available yet" instead of opening a
    checkout that would 404."""
    plans: dict[str, dict[str, Any]] = {}
    for variant in configured_variants().values():
        entry = plans.setdefault(
            variant.plan,
            {
                "plan": variant.plan,
                "credits": PLANS[variant.plan]["credits"],
                "rate_limit_rpm": PLANS[variant.plan]["rate_limit_rpm"],
                "variants": {},
            },
        )
        entry["variants"][variant.billing_cycle] = variant.variant_id
    return sorted(plans.values(), key=lambda p: p["credits"])


def _subscription_public(record: SubscriptionRecord | None) -> dict[str, Any] | None:
    if record is None:
        return None
    return {
        "subscription_id": record.subscription_id,
        "plan": record.plan,
        "billing_cycle": record.billing_cycle,
        "status": record.status,
        "entitles": record.entitles,
        "customer_id": record.customer_id,
        "email": record.email,
        "currency": record.currency,
        "amount_cents": record.amount_cents,
        "renews_at": record.renews_at.isoformat() if record.renews_at else None,
        "ends_at": record.ends_at.isoformat() if record.ends_at else None,
        "grace_until": record.grace_until.isoformat() if record.grace_until else None,
        "created_at": record.created_at.isoformat(),
        "updated_at": record.updated_at.isoformat(),
    }


@router.get("/usage", summary="Usage history for one account")
async def account_usage(
    _: Admin,
    user_id: str = Query(...),
    days: int = Query(30, ge=1, le=365),
) -> dict[str, Any]:
    """Credit balance, a daily series for the chart, and recent calls.

    Read from Postgres rather than the in-process buffer, because the whole
    point for the customer is seeing what happened last week — not what happened
    since the last deploy.
    """
    keys = get_store().for_user(user_id)
    if not keys:
        return {"keys": [], "totals": _empty_totals(), "daily": [], "recent": []}

    since = datetime.now(timezone.utc) - timedelta(days=days)
    events = await _load_events([k.key_id for k in keys], since)

    return {
        "keys": [_public(k) for k in keys],
        "totals": _totals(keys, events),
        "daily": _daily(events),
        "recent": [_event_row(e) for e in events[:100]],
    }


def _empty_totals() -> dict[str, Any]:
    return {
        "credits_limit": 0,
        "credits_used": 0,
        "credits_remaining": 0,
        "requests": 0,
        "cache_hit_rate": None,
        "mcp_share": None,
    }


def _totals(keys: list[ApiKeyRecord], events: list[dict[str, Any]]) -> dict[str, Any]:
    active = [k for k in keys if k.revoked_at is None]
    cached = sum(1 for e in events if e.get("cached"))
    over_mcp = sum(1 for e in events if e.get("channel") == "mcp")
    return {
        "credits_limit": sum(k.credits_limit for k in active),
        "credits_used": sum(k.credits_used for k in active),
        "credits_remaining": sum(k.credits_remaining for k in active),
        "requests": len(events),
        "cache_hit_rate": round(cached / len(events), 3) if events else None,
        "mcp_share": round(over_mcp / len(events), 3) if events else None,
    }


def _daily(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Credits and calls per day, oldest first — the shape a chart wants."""
    buckets: dict[str, dict[str, int]] = defaultdict(
        lambda: {"requests": 0, "credits": 0}
    )
    for event in events:
        day = str(event.get("created_at", ""))[:10]
        if not day:
            continue
        buckets[day]["requests"] += 1
        buckets[day]["credits"] += int(event.get("credits") or 0)
    return [{"date": day, **values} for day, values in sorted(buckets.items())]


def _event_row(event: dict[str, Any]) -> dict[str, Any]:
    return {
        "created_at": event.get("created_at"),
        "endpoint": event.get("endpoint"),
        "system": event.get("system"),
        "channel": event.get("channel", "rest"),
        "credits": event.get("credits"),
        "cached": event.get("cached"),
        "duration_ms": event.get("duration_ms"),
        "status_code": event.get("status_code"),
        "request_id": event.get("request_id"),
    }


async def _load_events(
    key_ids: list[str], since: datetime
) -> list[dict[str, Any]]:
    """The customer dashboard's slice: one account, newest first."""
    return await _query_events(since=since, key_ids=key_ids, limit=5_000)


async def _query_events(
    *,
    since: datetime | None = None,
    limit: int = 1_000,
    key_ids: list[str] | None = None,
    channel: str | None = None,
    status: int | None = None,
    endpoint: str | None = None,
    request_id: str | None = None,
    billable: str | None = None,
) -> list[dict[str, Any]]:
    """Usage events, newest first, from the database or the process buffer.

    Without a database this reads the in-memory window so the panels still show
    real numbers in local development instead of a blank page that looks broken.
    The filters are pushed down to PostgREST where there is one, and applied in
    Python where there is not; the fallback exists only for the memory-only mode.
    """
    storage = get_storage()

    if storage is None:
        rows = [
            {
                "api_key_id": e.api_key_id,
                "created_at": e.created_at.isoformat(),
                "endpoint": e.endpoint,
                "system": e.system,
                "channel": e.channel,
                "credits": e.credits,
                "cached": e.cached,
                "duration_ms": e.duration_ms,
                "status_code": e.status_code,
                "request_id": e.request_id,
            }
            for e in reversed(get_store().usage_events)
        ]
        owned = set(key_ids) if key_ids is not None else None
        keep = [
            row
            for row in rows
            if (owned is None or row["api_key_id"] in owned)
            and (since is None or str(row["created_at"]) >= since.isoformat())
            and (channel is None or row["channel"] == channel)
            and (status is None or row["status_code"] == status)
            and (endpoint is None or endpoint.lower() in str(row["endpoint"]).lower())
            and (request_id is None or row["request_id"] == request_id)
            and _billable_matches(row, billable)
        ]
        return keep[:limit]

    params: dict[str, str] = {
        "select": "*",
        "order": "created_at.desc",
        "limit": str(limit),
    }
    if since is not None:
        params["created_at"] = f"gte.{since.isoformat()}"
    if key_ids is not None:
        params["api_key_id"] = f"in.({','.join(key_ids)})"
    if channel is not None:
        params["channel"] = f"eq.{channel}"
    if status is not None:
        params["status_code"] = f"eq.{status}"
    if endpoint is not None:
        params["endpoint"] = f"ilike.*{endpoint}*"
    if request_id is not None:
        params["request_id"] = f"eq.{request_id}"
    if billable == "paid":
        params["credits"] = "gt.0"
    elif billable == "free":
        params["credits"] = "eq.0"

    return await storage.select("usage_events", params)


def _billable_matches(row: dict[str, Any], billable: str | None) -> bool:
    credits = int(row.get("credits") or 0)
    if billable == "paid":
        return credits > 0
    if billable == "free":
        return credits == 0
    return True


# ===========================================================================
# Operator console (§6.5). Not scoped to an account — that is the point.
# ===========================================================================

#: Windows the console offers. Days, because that is what the query filters on.
_WINDOWS = {"24h": 1, "7d": 7, "30d": 30}

#: Ceiling on rows pulled for an aggregate. §6.4 calls for hourly rollups so the
#: panel never scans millions of rows; until there is traffic worth rolling up,
#: this cap plus an honest `truncated` flag does the same job — the console says
#: the numbers cover the most recent N events rather than quietly showing a
#: total that is not one.
_STATS_ROW_LIMIT = 20_000

#: Duration buckets, in ms, chosen around the measured costs (§2.5): a bundle is
#: ~41 ms on the VPS, a transit scan ~932 ms.
_DURATION_BUCKETS = [10, 25, 50, 100, 250, 1000]

#: A key needs at least this many calls before an error rate means anything.
#: One failure out of three is 33% and says nothing about the client.
_MIN_CALLS_FOR_ERROR_RATE = 20

#: "Zero wywolan od 14 dni" (§6.5). A key minted yesterday is new, not idle, so
#: the age of the key counts too.
_IDLE_DAYS = 14


@router.get("/console/stats", summary="Aggregate traffic for the overview")
async def console_stats(
    _: Admin, window: str = Query("7d", pattern="^(24h|7d|30d)$")
) -> dict[str, Any]:
    """Tiles and series for `/admin/api` (§6.4, §6.5 pkt 1)."""
    days = _WINDOWS[window]
    since = datetime.now(timezone.utc) - timedelta(days=days)
    events = await _query_events(since=since, limit=_STATS_ROW_LIMIT)

    durations = sorted(int(e.get("duration_ms") or 0) for e in events)
    billable = [e for e in events if int(e.get("credits") or 0) > 0]
    errors = sum(1 for e in events if int(e.get("status_code") or 200) >= 500)
    cached = sum(1 for e in events if e.get("cached"))
    over_mcp = sum(1 for e in events if e.get("channel") == "mcp")

    return {
        "window": window,
        "since": since.isoformat(),
        # True when the cap was hit: the console must say "the last 20 000
        # calls", not present a partial count as a total.
        "truncated": len(events) >= _STATS_ROW_LIMIT,
        "tiles": {
            "requests": len(events),
            "billable_requests": len(billable),
            "clients": len({e.get("api_key_id") for e in events}),
            "credits": sum(int(e.get("credits") or 0) for e in events),
            "cache_hit_rate": _ratio(cached, len(events)),
            "error_rate": _ratio(errors, len(events)),
            "mcp_share": _ratio(over_mcp, len(events)),
            **_percentiles(durations),
            # Month to date, from the payments that actually happened — not
            # inferred from the plans on keys, which would count a comped
            # upgrade as revenue. Still `null` when no subscription has ever
            # existed: a dash means "nothing to show", and that is a different
            # statement from a month that genuinely earned 0 zl.
            "revenue_mtd": _revenue_mtd(),
        },
        "traffic": _traffic_series(events, hourly=days <= 1),
        "systems": _top_systems(events),
        "statuses": _status_groups(events),
        "durations": _duration_histogram(durations),
    }


def _revenue_mtd() -> dict[str, Any] | None:
    """Subscription payments since the first of the month, in minor units.

    Deliberately not scaled to the tile's `window` selector: "MTD" means month
    to date whichever traffic window is on screen, and a "revenue over the last
    24 h" figure would be read as monthly by the person glancing at it.
    """
    now = datetime.now(timezone.utc)
    month_start = now.replace(
        day=1, hour=0, minute=0, second=0, microsecond=0
    )
    return get_subscription_store().revenue_since(month_start)


def _ratio(part: int, total: int) -> float | None:
    return round(part / total, 4) if total else None


def _percentiles(sorted_durations: list[int]) -> dict[str, int | None]:
    if not sorted_durations:
        return {"p50": None, "p95": None, "p99": None}

    def at(fraction: float) -> int:
        index = min(len(sorted_durations) - 1, int(round(fraction * (len(sorted_durations) - 1))))
        return sorted_durations[index]

    return {"p50": at(0.50), "p95": at(0.95), "p99": at(0.99)}


def _traffic_series(events: list[dict[str, Any]], hourly: bool) -> list[dict[str, Any]]:
    """Calls over time, split REST vs MCP — which channel is growing (§6.5)."""
    width = 13 if hourly else 10  # '2026-08-03T14' or '2026-08-03'
    buckets: dict[str, dict[str, int]] = defaultdict(lambda: {"rest": 0, "mcp": 0})
    for event in events:
        bucket = str(event.get("created_at", ""))[:width]
        if not bucket:
            continue
        channel = "mcp" if event.get("channel") == "mcp" else "rest"
        buckets[bucket][channel] += 1
    return [{"bucket": key, **value} for key, value in sorted(buckets.items())]


def _top_systems(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """What is actually being bought — the ten systems worth promoting."""
    totals: dict[str, dict[str, int]] = defaultdict(
        lambda: {"requests": 0, "credits": 0}
    )
    for event in events:
        # Bundle calls name no single system; counted separately rather than
        # dropped, because they are the most valuable call we serve.
        system = event.get("system") or "bundle"
        totals[system]["requests"] += 1
        totals[system]["credits"] += int(event.get("credits") or 0)

    ranked = sorted(
        ({"system": name, **values} for name, values in totals.items()),
        key=lambda row: row["requests"],
        reverse=True,
    )
    return ranked[:10]


def _status_groups(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """2xx / 4xx / 429 / 5xx. 429 is split out: throttling is our decision, not
    the client's mistake, and it means something different from a bad request."""
    groups = {"2xx": 0, "4xx": 0, "429": 0, "5xx": 0}
    for event in events:
        status = int(event.get("status_code") or 200)
        if status == 429:
            groups["429"] += 1
        elif status >= 500:
            groups["5xx"] += 1
        elif status >= 400:
            groups["4xx"] += 1
        else:
            groups["2xx"] += 1
    return [{"group": name, "count": count} for name, count in groups.items()]


def _duration_histogram(sorted_durations: list[int]) -> list[dict[str, Any]]:
    labels = [f"<{_DURATION_BUCKETS[0]}"]
    labels += [
        f"{low}-{high}"
        for low, high in zip(_DURATION_BUCKETS, _DURATION_BUCKETS[1:])
    ]
    labels.append(f">{_DURATION_BUCKETS[-1]}")

    counts = [0] * len(labels)
    for duration in sorted_durations:
        index = len(_DURATION_BUCKETS)
        for position, edge in enumerate(_DURATION_BUCKETS):
            if duration < edge:
                index = position
                break
        counts[index] += 1
    return [
        {"bucket": label, "count": count} for label, count in zip(labels, counts)
    ]


@router.get("/console/events", summary="Recent calls, filterable")
async def console_events(
    _: Admin,
    limit: int = Query(1_000, ge=1, le=5_000),
    days: int = Query(30, ge=1, le=365),
    key_id: str | None = Query(None),
    channel: str | None = Query(None, pattern="^(rest|mcp)$"),
    status: int | None = Query(None, ge=100, le=599),
    endpoint: str | None = Query(None),
    request_id: str | None = Query(None),
    billable: str | None = Query(None, pattern="^(paid|free)$"),
) -> dict[str, Any]:
    """The last N calls (§6.5 pkt 4).

    `request_id` is the important filter: a customer quotes one in a support
    ticket and this turns "something broke yesterday" into a row.
    """
    since = datetime.now(timezone.utc) - timedelta(days=days)
    events = await _query_events(
        since=since,
        limit=limit,
        key_ids=[key_id] if key_id else None,
        channel=channel,
        status=status,
        endpoint=endpoint,
        request_id=request_id,
        billable=billable,
    )
    prefixes = {r.key_id: r.key_prefix for r in get_store().all_keys()}
    return {
        "events": [
            {
                **_event_row(event),
                "api_key_id": event.get("api_key_id"),
                # So the table can show `sk_live_a1b2` instead of an opaque id.
                "key_prefix": prefixes.get(str(event.get("api_key_id"))),
            }
            for event in events
        ],
        "truncated": len(events) >= limit,
    }


@router.get("/console/keys", summary="Every key, with the console's filters")
async def console_keys(
    _: Admin,
    filter_by: str = Query(
        "all", alias="filter", pattern="^(all|near_limit|idle|errors|revoked)$"
    ),
    days: int = Query(30, ge=1, le=365),
) -> dict[str, Any]:
    """The operator's key list and the three filters that do real work (§6.5).

    Each filter answers a question with an action attached: who to upsell before
    they hit the wall, who to win back before they leave, and whose problems are
    ours rather than theirs.
    """
    now = datetime.now(timezone.utc)
    since = now - timedelta(days=days)
    events = await _query_events(since=since, limit=_STATS_ROW_LIMIT)

    per_key: dict[str, dict[str, int]] = defaultdict(
        lambda: {"requests": 0, "errors": 0, "credits": 0}
    )
    for event in events:
        stats = per_key[str(event.get("api_key_id"))]
        stats["requests"] += 1
        stats["credits"] += int(event.get("credits") or 0)
        if int(event.get("status_code") or 200) >= 500:
            stats["errors"] += 1

    rows = []
    for record in get_store().all_keys():
        stats = per_key.get(record.key_id, {"requests": 0, "errors": 0, "credits": 0})
        usage_ratio = (
            record.credits_used / record.credits_limit if record.credits_limit else 0.0
        )
        error_rate = _ratio(stats["errors"], stats["requests"])
        rows.append(
            {
                **_public(record),
                "user_id": record.user_id,
                "usage_ratio": round(usage_ratio, 4),
                "requests": stats["requests"],
                "credits_in_window": stats["credits"],
                "errors_5xx": stats["errors"],
                "error_rate": error_rate,
                "idle_days": _idle_days(record, now),
            }
        )

    return {"keys": [row for row in rows if _passes(row, filter_by)], "filter": filter_by}


def _idle_days(record: ApiKeyRecord, now: datetime) -> int | None:
    """Days since the last call, or since the key was minted if never used."""
    reference = record.last_used_at or record.created_at
    if reference is None:
        return None
    return max(0, (now - reference).days)


def _passes(row: dict[str, Any], filter_by: str) -> bool:
    revoked = row["revoked_at"] is not None
    if filter_by == "revoked":
        return revoked
    if filter_by == "all":
        return True
    if revoked:
        # A revoked key cannot be upsold, won back, or broken on our side.
        return False
    if filter_by == "near_limit":
        return row["usage_ratio"] > 0.8
    if filter_by == "idle":
        return (row["idle_days"] or 0) >= _IDLE_DAYS
    if filter_by == "errors":
        return (
            row["requests"] >= _MIN_CALLS_FOR_ERROR_RATE
            and (row["error_rate"] or 0) > 0.01
        )
    return True


@router.post("/console/keys", status_code=201, summary="Mint a key as the operator")
async def console_create_key(
    _: Admin,
    name: Annotated[str, Body(embed=True)] = "default",
    plan: Annotated[str, Body(embed=True)] = "free",
    user_id: Annotated[str | None, Body(embed=True)] = None,
    entitlements: Annotated[list[str] | None, Body(embed=True)] = None,
    locale: Annotated[str, Body(embed=True)] = "pl",
) -> dict[str, Any]:
    """Like `POST /admin/keys`, but the account is optional.

    The operator mints keys that belong to nobody yet — the landing page's demo
    key, a partner's trial — and the schema allows `user_id` to be null for
    exactly that. The customer route keeps requiring one, because a key created
    from the dashboard without an owner would be unreachable.
    """
    if plan not in PLANS:
        raise ApiError(
            "INVALID_REQUEST",
            f"Unknown plan {plan!r}. Expected one of: {', '.join(sorted(PLANS))}.",
            field="plan",
        )

    store = get_store()
    if not isinstance(store, PersistentKeyStore):
        raise ApiError(
            "CALCULATION_ERROR",
            "Refusing to mint a key without durable storage: it would stop "
            "working at the next restart.",
        )

    raw, record = await store.create_persistent(
        name=name,
        plan=plan,
        user_id=user_id,
        entitlements=entitlements,
        locale=locale,
    )
    logger.info("Operator wydal klucz %s (%s, plan %s)", record.key_id, name, plan)
    return {"key": raw, **_public(record)}


@router.get("/console/keys/{key_id}", summary="One key in detail")
async def console_key_detail(
    _: Admin,
    key_id: Annotated[str, Path()],
    days: int = Query(30, ge=1, le=365),
) -> dict[str, Any]:
    record = get_store().get_by_id(key_id)
    if record is None:
        raise ApiError("UNKNOWN_KNOWLEDGE_KEY", "No such key.")

    since = datetime.now(timezone.utc) - timedelta(days=days)
    events = await _load_events([key_id], since)

    systems: dict[str, int] = defaultdict(int)
    for event in events:
        systems[str(event.get("system") or "bundle")] += 1

    return {
        "key": {**_public(record), "user_id": record.user_id},
        "totals": _totals([record], events),
        "daily": _daily(events),
        "systems": [
            {"system": name, "requests": count}
            for name, count in sorted(
                systems.items(), key=lambda item: item[1], reverse=True
            )
        ],
        "recent": [_event_row(event) for event in events[:100]],
    }


@router.patch("/console/keys/{key_id}", summary="Change a plan, grant credits")
async def console_update_key(
    _: Admin,
    key_id: Annotated[str, Path()],
    reason: Annotated[str, Body(embed=True)],
    plan: Annotated[str | None, Body(embed=True)] = None,
    entitlements: Annotated[list[str] | None, Body(embed=True)] = None,
    credits_grant: Annotated[int, Body(embed=True)] = 0,
) -> dict[str, Any]:
    """Edit a key, on the record.

    `reason` is required. There is no audit table yet — it arrives with payments
    in phase 9, where money-adjacent changes start accumulating — so for now the
    reason goes to the process log, which is at least somewhere a question three
    months from now can be answered from.

    Granting credits raises the limit rather than lowering the used count: what
    a customer consumed is a fact and editing it would destroy the only record
    of it. The grant is visible as a limit that no longer matches the plan.
    """
    if not reason.strip():
        raise ApiError(
            "INVALID_REQUEST",
            "A reason is required: this is the only audit trail there is.",
            field="reason",
        )

    store = get_store()
    record = store.get_by_id(key_id)
    if record is None:
        raise ApiError("UNKNOWN_KNOWLEDGE_KEY", "No such key.")

    changes: dict[str, Any] = {}

    if plan is not None:
        if plan not in PLANS:
            raise ApiError(
                "INVALID_REQUEST",
                f"Unknown plan {plan!r}. Expected one of: {', '.join(sorted(PLANS))}.",
                field="plan",
            )
        settings = PLANS[plan]
        record.plan = plan
        # A plan is its numbers. Carrying the old limits across would leave the
        # word "business" attached to free-tier quotas.
        record.credits_limit = settings["credits"]
        record.rate_limit_rpm = settings["rate_limit_rpm"]
        record.entitlements = list(settings["entitlements"])
        changes.update(
            plan=plan,
            credits_limit=record.credits_limit,
            rate_limit_rpm=record.rate_limit_rpm,
            entitlements=record.entitlements,
        )

    if entitlements is not None:
        record.entitlements = list(entitlements)
        changes["entitlements"] = record.entitlements

    if credits_grant:
        if credits_grant < 0:
            raise ApiError(
                "INVALID_REQUEST",
                "Credits can be granted, not taken back. Change the plan instead.",
                field="credits_grant",
            )
        record.credits_limit += credits_grant
        changes["credits_limit"] = record.credits_limit

    if not changes:
        raise ApiError("INVALID_REQUEST", "Nothing to change.")

    logger.info(
        "Operator zmienil klucz %s: %s; powod: %s", key_id, changes, reason.strip()
    )

    # Written now, not at the next flush: rare, consequential, and a plan change
    # lost to a restart would be discovered as a billing complaint.
    if isinstance(store, PersistentKeyStore):
        await store.persist_fields(key_id, changes)

    return {"key": {**_public(record), "user_id": record.user_id}, "changed": changes}


@router.post("/console/keys/{key_id}/revoke", summary="Revoke any key")
async def console_revoke_key(
    _: Admin, key_id: Annotated[str, Path()]
) -> dict[str, Any]:
    """Revoke without an account id.

    The customer route requires `user_id` and must keep requiring it. The
    operator route cannot: a demo or partner key has no owner at all, and there
    is no account to check it against.
    """
    store = get_store()
    if store.get_by_id(key_id) is None:
        raise ApiError("UNKNOWN_KNOWLEDGE_KEY", "No such key.")

    if isinstance(store, PersistentKeyStore):
        revoked = await store.revoke_persistent(key_id)
    else:
        revoked = store.revoke_by_id(key_id)

    logger.info("Operator odwolal klucz %s", key_id)
    return {"revoked": revoked, "key_id": key_id}


@router.get("/console/clients", summary="OAuth clients registered through DCR")
async def console_clients(_: Admin) -> dict[str, Any]:
    return {"clients": get_provider().describe_clients()}


@router.post("/console/clients/{client_id}/block", summary="Block an OAuth client")
async def console_block_client(
    _: Admin, client_id: Annotated[str, Path()]
) -> dict[str, Any]:
    """The button for an application misbehaving. Takes effect immediately."""
    blocked = await get_provider().block_client(client_id)
    if not blocked:
        raise ApiError(
            "UNKNOWN_KNOWLEDGE_KEY",
            "No such OAuth client, or it is already blocked.",
        )
    logger.info("Operator zablokowal klienta OAuth %s", client_id)
    return {"blocked": True, "client_id": client_id}


@router.post("/console/subscriptions/apply", summary="Apply a LemonSqueezy event")
async def console_apply_subscription(
    _: Admin,
    event_key: Annotated[str, Body(embed=True)],
    event_name: Annotated[str, Body(embed=True)],
    subscription_id: Annotated[str, Body(embed=True)],
    variant_id: Annotated[str | None, Body(embed=True)] = None,
    user_id: Annotated[str | None, Body(embed=True)] = None,
    email: Annotated[str | None, Body(embed=True)] = None,
    status: Annotated[str | None, Body(embed=True)] = None,
    customer_id: Annotated[str | None, Body(embed=True)] = None,
    renews_at: Annotated[str | None, Body(embed=True)] = None,
    ends_at: Annotated[str | None, Body(embed=True)] = None,
    amount_cents: Annotated[int | None, Body(embed=True)] = None,
    currency: Annotated[str | None, Body(embed=True)] = None,
    # Carried through `checkout_data.custom` from the dashboard, so a key minted
    # by a payment is written to in the language its owner was reading.
    locale: Annotated[str | None, Body(embed=True)] = None,
) -> dict[str, Any]:
    """The one call the subscriptions webhook makes. Idempotent by `event_key`.

    **Why one endpoint and not a sequence.** The obvious alternative — list the
    account's keys, pick one, PATCH it — is three round trips inside a channel
    LemonSqueezy retries on any non-2xx. Three steps in a retried path are three
    places for the state to end up half-applied, and the half-applied cases are
    the ones nobody reproduces. This does the whole thing or none of it, and
    says which in the response.

    Never returns a 4xx for a situation the caller cannot fix: an unconfigured
    module, an unknown variant, an unmatched account and a replay all come back
    200 with a `reason`, because the correct behaviour for all four is for
    LemonSqueezy to stop retrying. Only a genuinely broken request — a missing
    key, a plan that does not exist — is an error.
    """
    if not event_key.strip() or not subscription_id.strip():
        raise ApiError(
            "INVALID_REQUEST",
            "event_key i subscription_id sa wymagane: bez nich nie da sie "
            "odroznic ponowienia od nowego zdarzenia.",
        )

    outcome = await apply_subscription_event(
        event_key=event_key.strip(),
        event_name=event_name.strip(),
        subscription_id=subscription_id.strip(),
        variant_id=str(variant_id) if variant_id else None,
        user_id=user_id,
        email=email,
        status=status,
        customer_id=str(customer_id) if customer_id else None,
        renews_at=parse_timestamp(renews_at),
        ends_at=parse_timestamp(ends_at),
        amount_cents=amount_cents,
        currency=currency,
        locale=locale,
    )

    key_id = outcome.get("key_id")
    record = get_store().get_by_id(str(key_id)) if key_id else None
    return {**outcome, "key": _public(record) if record else None}


@router.get("/console/subscriptions", summary="Who pays, how much, since when")
async def console_subscriptions(
    _: Admin,
    status: str | None = Query(None),
) -> dict[str, Any]:
    """The operator's subscription view (§6.5, phase 9).

    Reports the configured variants alongside the subscriptions, because the
    first question when something looks wrong is going to be "is this thing even
    switched on" — and until the store passes audit the honest answer is no.
    """
    store = get_subscription_store()
    prefixes = {r.key_id: r.key_prefix for r in get_store().all_keys()}

    rows = [
        {
            **(_subscription_public(record) or {}),
            "user_id": record.user_id,
            "key_id": record.key_id,
            "key_prefix": prefixes.get(record.key_id or ""),
            "variant_id": record.variant_id,
        }
        for record in store.all()
        if status is None or record.status == status
    ]

    return {
        "enabled": subscriptions_enabled(),
        "subscriptions": rows,
        "variants": [
            {
                "variant_id": v.variant_id,
                "plan": v.plan,
                "billing_cycle": v.billing_cycle,
            }
            for v in configured_variants().values()
        ],
        "recent_events": [
            {
                "event_name": e.event_name,
                "subscription_id": e.subscription_id,
                "amount_cents": e.amount_cents,
                "currency": e.currency,
                "created_at": e.created_at.isoformat(),
            }
            for e in store.events()[:100]
        ],
    }


@router.get("/console/health", summary="Process and machine health")
async def console_health(_: Admin) -> dict[str, Any]:
    """Health, with the §2.5 thresholds attached (§6.5 pkt 5).

    The thresholds travel with the numbers so the page draws warning lines
    without keeping a second copy of them, and so the alerting added in phase 10
    reads the same definition rather than a similar one.
    """
    settings = get_settings()
    return {
        "engine_version": ENGINE_VERSION,
        "process": {
            "uptime_seconds": process_uptime_seconds(),
            "environment": settings.env,
            "persistent_storage": get_storage() is not None,
            "redis": settings.use_redis,
            "keys_loaded": len(get_store().all_keys()),
        },
        "system": read_system_health(),
        "calculations": {"slots": settings.max_concurrent_calculations},
        # Transits do not go through a queue yet — that is a deployment task
        # (§2.5, DEFERRED_VPS_TASKS 5). Reporting depth 0 would say "the queue is
        # empty", which is a different and untrue statement.
        "queue": {
            "available": False,
            "reason": (
                "Tranzyty nie ida jeszcze przez kolejke RQ. Wchodzi razem "
                "z wdrozeniem API na VPS (Faza 10)."
            ),
        },
        "thresholds": THRESHOLDS,
    }
