"""Request-scoped dependencies: authentication and metering.

The order in the middleware chain from §2.3 is deliberate and enforced here:

    auth -> entitlements -> rate limit -> quota -> cache -> metering

Entitlements are checked before the rate limit so a customer on the wrong plan
learns that immediately rather than after being throttled. Credits are charged
only on success — a 422 for a bad timezone must not cost anyone anything.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Request

from app.auth import ApiKeyRecord, UsageEvent, get_store
from app.errors import ApiError


def _bearer_token(request: Request) -> str:
    header = request.headers.get("Authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise ApiError(
            "INVALID_API_KEY",
            "Provide your key as 'Authorization: Bearer sk_live_...'.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return token.strip()


async def require_api_key(request: Request) -> ApiKeyRecord:
    """Authenticate, then apply the per-key rate limit."""
    store = get_store()
    record = store.verify(_bearer_token(request))
    if record is None:
        raise ApiError(
            "INVALID_API_KEY",
            "This API key is not valid, or has been revoked.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    store.check_rate_limit(record)
    request.state.api_key = record
    return record


ApiKey = Annotated[ApiKeyRecord, Depends(require_api_key)]


def meter(
    request: Request,
    record: ApiKeyRecord,
    endpoint: str,
    systems: list[str],
    credits: int,
    payload: dict,
    duration_ms: int,
) -> None:
    """Charge the key and record the usage event.

    Called after a successful calculation, never before: a failed request costs
    the client nothing. Cached responses are still charged — the client received
    the answer they asked for — but flagged, so the dashboard can show a hit rate.
    """
    store = get_store()
    store.charge(record, credits)
    store.record_usage(
        UsageEvent(
            api_key_id=record.key_id,
            endpoint=endpoint,
            system=systems[0] if len(systems) == 1 else None,
            credits=credits,
            cached=bool(payload.get("meta", {}).get("cached")),
            duration_ms=duration_ms,
            status_code=200,
            request_id=getattr(request.state, "request_id", "req_unknown"),
        )
    )
