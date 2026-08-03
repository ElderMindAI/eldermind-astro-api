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
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, Path, Query, Request

from app.auth import PLANS, ApiKeyRecord, PersistentKeyStore, get_store
from app.errors import ApiError
from app.storage import get_storage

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
        "credits_limit": record.credits_limit,
        "credits_used": record.credits_used,
        "credits_remaining": record.credits_remaining,
        "rate_limit_rpm": record.rate_limit_rpm,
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

    raw, record = await store.create_persistent(name=name, plan=plan, user_id=user_id)
    return {"key": raw, **_public(record)}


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
    """Durable history, newest first, with an in-memory fallback.

    Without a database this falls back to the process buffer so the dashboard
    still works in local development instead of showing a blank page and looking
    broken.
    """
    storage = get_storage()
    if storage is None:
        owned = set(key_ids)
        return [
            {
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
            if e.api_key_id in owned
        ]

    return await storage.select(
        "usage_events",
        {
            "select": "*",
            "api_key_id": f"in.({','.join(key_ids)})",
            "created_at": f"gte.{since.isoformat()}",
            "order": "created_at.desc",
            "limit": "5000",
        },
    )
