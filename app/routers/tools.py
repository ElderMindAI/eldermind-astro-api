"""Primitives and utilities: raw ephemeris, geocoding, knowledge, catalogue.

`/v1/ephemeris/positions` is the interesting one commercially. It takes no birth
data, so it processes no personal data at all — which makes it the right
endpoint for the free tier, the landing-page demo and the no-auth `astro-lite`
MCP server (§9.3), with none of the GDPR weight the chart endpoints carry.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Path, Request

from eldermind_core import ENGINE_VERSION
from eldermind_core.core.config import PLANET_IDS
from eldermind_core.core.errors import EldermindCoreError
from eldermind_core.knowledge import AVAILABLE, load as load_knowledge
from eldermind_core.profile import ALL_SYSTEMS, credits_for
from eldermind_core.services.ephemeris import (
    _utc_to_julian_day_ut,
    compute_all_planets,
    compute_draconic_chart,
    compute_houses,
)
from eldermind_core.services.geocoder import resolve_location_and_time

from app.auth import ApiKeyRecord, assert_has_credits, get_store
from app.concurrency import run_calculation
from app.dependencies import ApiKey, record_call
from app.errors import ApiError
from app.schemas import (
    EphemerisRequest,
    ErrorResponse,
    GeocodeRequest,
    SystemCatalogue,
)

router = APIRouter(prefix="/v1", tags=["tools"])


def _meter(
    request: Request,
    record: ApiKeyRecord,
    endpoint: str,
    credits: int,
    started: float,
    system: str | None = None,
) -> None:
    """Charge and record one call on these routes.

    Until phase 8 nothing in this module recorded anything: `/v1/ephemeris/positions`
    charged a credit and wrote no event, so the credits shown in the console
    disagreed with the credits actually taken. Nothing here goes through the
    response cache, hence `cached=False` rather than a lookup.
    """
    record_call(
        record,
        endpoint=endpoint,
        system=system,
        credits=credits,
        cached=False,
        duration_ms=int((time.perf_counter() - started) * 1000),
        request_id=getattr(request.state, "request_id", "req_unknown"),
    )

_SYSTEM_DESCRIPTIONS = {
    "western": "Tropical natal chart with Placidus houses and Ptolemaic aspects.",
    "vedic": "Sidereal Lahiri chart, nakshatras, Vimshottari Dasha, Sade Sati.",
    "human_design": "Type, strategy, authority, profile, centres, channels, gates.",
    "gene_keys": "Hologenetic profile: Activation, Venus and Pearl sequences.",
    "matrix": "Matrix of Destiny vertices, lines and decade timeline.",
    "bazi": "Four Pillars, Day Master, Ten Gods, element balance, Da Yun.",
    "numerology": "Pythagorean numbers from the date and, optionally, the name.",
    "draconic": "Zodiac rotated to the True North Node.",
}


def _parse_instant(raw: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ApiError(
            "INVALID_REQUEST",
            f"Could not parse {raw!r} as an ISO 8601 datetime.",
            field="datetime_utc",
        ) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _positions(
    instant: datetime,
    bodies: list[str] | None,
    zodiac: str,
    latitude: float | None,
    longitude: float | None,
    house_system: str,
) -> dict[str, Any]:
    jd_ut = _utc_to_julian_day_ut(instant)

    if zodiac == "draconic":
        payload = compute_draconic_chart(jd_ut=jd_ut)
        planets = payload.get("planets", [])
        extra: dict[str, Any] = {
            "north_node_longitude": payload.get("north_node_longitude")
        }
    else:
        planets = compute_all_planets(jd_ut=jd_ut, sidereal=(zodiac == "sidereal"))
        extra = {}

    if bodies:
        wanted = {name.lower() for name in bodies}
        planets = [p for p in planets if p.get("name", "").lower() in wanted]

    result: dict[str, Any] = {
        "julian_day_ut": round(jd_ut, 8),
        "datetime_utc": instant.isoformat().replace("+00:00", "Z"),
        "zodiac": zodiac,
        "bodies": planets,
        **extra,
    }

    if latitude is not None and longitude is not None:
        ascendant, midheaven, houses = compute_houses(
            jd_ut=jd_ut,
            latitude=latitude,
            longitude=longitude,
            sidereal=(zodiac == "sidereal"),
            house_system=house_system,
        )
        result.update(
            {"ascendant": ascendant, "midheaven": midheaven, "houses": houses}
        )

    return result


@router.post(
    "/ephemeris/positions",
    summary="Planetary positions at an instant · 1 credit",
    description=(
        "Where the bodies were at a given moment. Requires no birth data and "
        "processes no personal data, so it is available on the free tier.\n\n"
        "Supply `latitude` and `longitude` to also receive the Ascendant, "
        "Midheaven and house cusps; without them only body positions are returned."
    ),
    responses={
        400: {"model": ErrorResponse},
        422: {"model": ErrorResponse, "description": "House system undefined at this latitude"},
    },
)
async def ephemeris_positions(
    request: Request, body: EphemerisRequest, api_key: ApiKey
) -> dict[str, Any]:
    started = time.perf_counter()
    instant = _parse_instant(body.datetime_utc)
    if body.bodies:
        known = {name.lower() for name in PLANET_IDS}
        unknown = [b for b in body.bodies if b.lower() not in known]
        if unknown:
            raise ApiError(
                "INVALID_REQUEST",
                f"Unknown bodies: {', '.join(unknown)}. "
                f"Supported: {', '.join(PLANET_IDS)}.",
                field="bodies",
            )

    assert_has_credits(api_key, 1)
    result = await run_calculation(
        _positions,
        instant,
        body.bodies,
        body.zodiac,
        body.latitude,
        body.longitude,
        body.house_system,
    )
    _meter(request, api_key, "/v1/ephemeris/positions", 1, started)
    return result


@router.post(
    "/utils/geocode",
    summary="Place name to coordinates and timezone · free",
    description=(
        "Resolves a free-text place to latitude, longitude and IANA timezone.\n\n"
        "Exists because language models have place names, never coordinates — "
        "without this step every MCP flow stalls at the first question."
    ),
    responses={422: {"model": ErrorResponse, "description": "Place could not be resolved"}},
)
async def geocode(
    request: Request, body: GeocodeRequest, api_key: ApiKey
) -> dict[str, Any]:
    from datetime import date, time as _time

    started = time.perf_counter()
    # Free: it costs us a network call, not CPU, and charging for it would
    # discourage the one step that makes every downstream MCP flow work.
    resolved = await run_calculation(
        resolve_location_and_time,
        birth_place=body.place,
        local_date=date(2000, 1, 1),
        local_time=_time(12, 0),
    )
    # Recorded at zero credits: free is not the same as invisible, and this call
    # opens most sessions. The console filters billable from free.
    _meter(request, api_key, "/v1/utils/geocode", 0, started)
    return {
        "query": body.place,
        "latitude": resolved.latitude,
        "longitude": resolved.longitude,
        "timezone": resolved.timezone,
    }


@router.get(
    "/knowledge/{system}",
    summary="Knowledge base for one system · 1 credit",
    description=(
        "Descriptive reference material: gates, channels, lines, centres, types, "
        "authorities, profiles, Gene Keys. Nothing here participates in a "
        "calculation — it is what turns a gate number into readable text."
    ),
    responses={404: {"model": ErrorResponse}},
)
async def knowledge(
    request: Request,
    api_key: ApiKey,
    system: str = Path(description=f"One of: {', '.join(sorted(AVAILABLE))}"),
) -> dict[str, Any]:
    started = time.perf_counter()
    if system not in AVAILABLE:
        raise ApiError(
            "UNKNOWN_KNOWLEDGE_KEY",
            f"Unknown knowledge set {system!r}. Available: {', '.join(sorted(AVAILABLE))}.",
            field="system",
        )
    # Charged from phase 8. The summary above, §3.2 and the MCP tool
    # `lookup_knowledge` all said one credit while this route took none — the
    # same material cost different amounts depending on which door you came in.
    assert_has_credits(api_key, 1)
    entries = load_knowledge(system)
    _meter(request, api_key, f"/v1/knowledge/{system}", 1, started, system=system)
    return {"system": system, "entries": entries}


@router.get(
    "/knowledge/{system}/{key}",
    summary="One knowledge entry · 1 credit",
    responses={404: {"model": ErrorResponse}},
)
async def knowledge_entry(
    request: Request, system: str, key: str, api_key: ApiKey
) -> dict[str, Any]:
    started = time.perf_counter()
    if system not in AVAILABLE:
        raise ApiError(
            "UNKNOWN_KNOWLEDGE_KEY",
            f"Unknown knowledge set {system!r}. Available: {', '.join(sorted(AVAILABLE))}.",
            field="system",
        )
    entries = load_knowledge(system)
    if key not in entries:
        raise ApiError(
            "UNKNOWN_KNOWLEDGE_KEY",
            f"No entry {key!r} in {system!r}.",
            field="key",
        )
    # After the lookups, so an unknown key costs nothing — same rule as a
    # rejected chart request.
    assert_has_credits(api_key, 1)
    _meter(request, api_key, f"/v1/knowledge/{system}", 1, started, system=system)
    return {"system": system, "key": key, "entry": entries[key]}


@router.get(
    "/meta/usage",
    summary="Your credit balance and recent calls · free",
    description=(
        "Consumption for the authenticated key. Contains metrics only — no birth "
        "data, no names, nothing that identifies the people you computed (§7.2)."
    ),
)
async def usage(api_key: ApiKey) -> dict[str, Any]:
    events = [e for e in get_store().usage_events if e.api_key_id == api_key.key_id]
    cached = sum(1 for e in events if e.cached)
    return {
        "key_prefix": api_key.key_prefix,
        "plan": api_key.plan,
        "entitlements": api_key.entitlements,
        "credits_limit": api_key.credits_limit,
        "credits_used": api_key.credits_used,
        "credits_remaining": api_key.credits_remaining,
        "rate_limit_rpm": api_key.rate_limit_rpm,
        "requests_total": len(events),
        "cache_hit_rate": round(cached / len(events), 3) if events else None,
        "recent": [
            {
                "endpoint": e.endpoint,
                "system": e.system,
                "credits": e.credits,
                "cached": e.cached,
                "duration_ms": e.duration_ms,
                "status_code": e.status_code,
                "request_id": e.request_id,
                "created_at": e.created_at.isoformat(),
            }
            for e in events[-100:]
        ],
    }


@router.get(
    "/meta/systems",
    response_model=SystemCatalogue,
    summary="Catalogue of systems and their credit cost · free",
)
async def catalogue() -> SystemCatalogue:
    from eldermind_core.detail import DETAIL_LEVELS

    return SystemCatalogue(
        engine_version=ENGINE_VERSION,
        systems=[
            {
                "key": key,
                "name": key.replace("_", " ").title(),
                "credits": credits_for([key]),
                "description": _SYSTEM_DESCRIPTIONS[key],
            }
            for key in ALL_SYSTEMS
        ],
        detail_levels=list(DETAIL_LEVELS),
    )
