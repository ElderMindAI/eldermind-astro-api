"""Request-scoped dependencies: authentication and metering.

The order in the middleware chain from §2.3 is deliberate and enforced here:

    auth -> entitlements -> rate limit -> quota -> cache -> metering

Entitlements are checked before the rate limit so a customer on the wrong plan
learns that immediately rather than after being throttled. Credits are charged
only on success — a 422 for a bad timezone must not cost anyone anything.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import Depends, Request

from app.auth import ApiKeyRecord, UsageEvent, get_store
from app.errors import ApiError
from app.oauth import get_provider
from app.oauth_routes import unauthenticated_challenge


def _bearer_token(request: Request) -> str:
    header = request.headers.get("Authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise ApiError(
            "INVALID_API_KEY",
            "Provide your key as 'Authorization: Bearer sk_live_...', or "
            "connect through the OAuth flow.",
            headers={"WWW-Authenticate": unauthenticated_challenge()},
        )
    return token.strip()


def resolve_bearer(token: str) -> ApiKeyRecord | None:
    """Resolve a bearer token, whichever kind it is.

    Two credentials reach this service and both end up as the same record: a raw
    API key (Cursor, VS Code, scripts) and an OAuth access token (Claude.ai and
    other chat connectors). Downstream code never learns which one it was, so
    entitlements, credits and rate limits are enforced in exactly one place.
    """
    record = get_store().verify(token)
    if record is not None:
        return record
    return get_provider().resolve(token)


async def require_api_key(request: Request) -> ApiKeyRecord:
    """Authenticate, then apply the per-key rate limit."""
    record = resolve_bearer(_bearer_token(request))
    if record is None:
        raise ApiError(
            "INVALID_API_KEY",
            "This credential is not valid, has expired, or has been revoked.",
            # RFC 9728: pointing at the metadata is what lets a connector
            # discover the OAuth flow instead of just failing.
            headers={"WWW-Authenticate": unauthenticated_challenge()},
        )

    get_store().check_rate_limit(record)
    request.state.api_key = record
    return record


ApiKey = Annotated[ApiKeyRecord, Depends(require_api_key)]


def new_request_id() -> str:
    """Mint the id a client quotes back to us when reporting a problem.

    Defined here rather than in the HTTP middleware because MCP tools need the
    same format: the operator console lets you paste a `request_id` and see the
    call, and that has to work whichever channel the call arrived over.
    """
    return f"req_{uuid.uuid4().hex[:22]}"


def record_call(
    record: ApiKeyRecord,
    endpoint: str,
    system: str | None,
    credits: int,
    cached: bool,
    duration_ms: int,
    request_id: str,
    channel: str = "rest",
) -> None:
    """Charge the key and record the usage event. The only place either happens.

    Called after a successful calculation, never before: a failed request costs
    the client nothing. Cached responses are still charged — the client received
    the answer they asked for — but flagged, so the dashboard can show a hit rate.

    **Free calls are recorded too, with `credits=0`.** The share of traffic
    arriving over MCP is what decides whether to invest in MCP directories or in
    SEO (§6.5), and `resolve_birth_data` is the first call of nearly every MCP
    session. Counting only the billable ones would understate exactly the number
    the decision rests on. The console filters on `credits > 0` when the question
    is about money rather than about traffic.
    """
    store = get_store()
    store.charge(record, credits)

    # Checked here rather than by a second system watching from outside: this is
    # already the one place credits move, and a monitor that polls would either
    # miss the crossing or duplicate this arithmetic (§5.6). Never raises, and
    # the send itself is detached from the request.
    from app.notifications import notify_usage_if_crossed

    notify_usage_if_crossed(record)

    store.record_usage(
        UsageEvent(
            api_key_id=record.key_id,
            endpoint=endpoint,
            system=system,
            credits=credits,
            cached=cached,
            duration_ms=duration_ms,
            status_code=200,
            request_id=request_id,
            channel=channel,
        )
    )


def meter(
    request: Request,
    record: ApiKeyRecord,
    endpoint: str,
    systems: list[str],
    credits: int,
    payload: dict,
    duration_ms: int,
) -> None:
    """`record_call` for a REST request, reading what it can off the request."""
    record_call(
        record,
        endpoint=endpoint,
        system=systems[0] if len(systems) == 1 else None,
        credits=credits,
        cached=bool(payload.get("meta", {}).get("cached")),
        duration_ms=duration_ms,
        request_id=getattr(request.state, "request_id", "req_unknown"),
        channel="rest",
    )
