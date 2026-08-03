"""The eight per-system endpoints plus the bundle (§3.2).

Each system gets its own route so usage can be metered and sold per system —
that was bloker B3. The handlers are deliberately thin: everything real happens
in `app.service`, which the MCP tools call too.
"""

from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, Request

from eldermind_core.profile import (
    ALL_SYSTEMS,
    MAX_TRANSIT_MONTHS,
    credits_for,
    credits_for_transits,
)

from app.auth import (
    assert_detail_allowed,
    assert_entitled,
    assert_has_credits,
    assert_transits_allowed,
)
from app.dependencies import ApiKey, meter
from app.schemas import ErrorResponse, ProfileRequest, SystemRequest, TransitRequest
from app.service import compute, compute_single, compute_transits

router = APIRouter(prefix="/v1", tags=["systems"])

_COMMON_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {"model": ErrorResponse, "description": "Malformed request"},
    401: {"model": ErrorResponse, "description": "Missing or invalid API key"},
    402: {"model": ErrorResponse, "description": "Credit balance exhausted"},
    403: {"model": ErrorResponse, "description": "Plan does not include this system"},
    422: {"model": ErrorResponse, "description": "Input rejected (timezone, DST, date range)"},
    429: {"model": ErrorResponse, "description": "Rate limit exceeded"},
    503: {"model": ErrorResponse, "description": "Calculation queue saturated"},
}

#: Route suffix, engine key, human name, one-line description.
_SYSTEMS: list[tuple[str, str, str, str]] = [
    (
        "/western/natal",
        "western",
        "Western astrology",
        "Tropical natal chart: eleven bodies, Placidus houses, Ptolemaic aspects "
        "within an 8° orb, Ascendant and Midheaven.",
    ),
    (
        "/vedic/chart",
        "vedic",
        "Vedic astrology (Jyotish)",
        "Sidereal Lahiri positions, Whole Sign houses, 27 nakshatras with padas, "
        "Vimshottari Dasha, Sade Sati and the Avakahada Chakra.",
    ),
    (
        "/human-design/chart",
        "human_design",
        "Human Design",
        "Type, strategy, authority, profile, definition, defined and open centres, "
        "channels, all 64 gates by line for Personality and Design, incarnation cross. "
        "The Design moment is solved exactly (Newton-Raphson on the Sun's 88°), not "
        "approximated as 88 days.",
    ),
    (
        "/gene-keys/profile",
        "gene_keys",
        "Gene Keys",
        "Hologenetic profile: the Activation, Venus and Pearl sequences — 14 spheres.",
    ),
    (
        "/matrix/destiny",
        "matrix",
        "Matrix of Destiny",
        "Core vertices, intermediate points, karmic/wealth/relationship lines, "
        "Personal Destiny 40 and the decade timeline.",
    ),
    (
        "/bazi/chart",
        "bazi",
        "BaZi (Four Pillars)",
        "Four pillars with hidden stems, Day Master, the Ten Gods, five-element "
        "balance, Useful God, Na Yin and the Da Yun luck pillars.",
    ),
    (
        "/numerology/profile",
        "numerology",
        "Pythagorean numerology",
        "Life Path, Expression, Soul Urge, Personality, Maturity, Day Number and "
        "Personal Year. Master numbers 11/22/33 are preserved. Name-derived numbers "
        "require full_name; without it they return null.",
    ),
    (
        "/draconic/chart",
        "draconic",
        "Draconic chart",
        "The tropical zodiac rotated so 0° Aries sits on the True North Node.",
    ),
]


def _register(path: str, key: str, name: str, description: str) -> None:
    # The system key is captured by closure, never as a parameter: FastAPI reads
    # the handler signature to build the OpenAPI schema, so an extra argument
    # would surface as a spurious query parameter on every endpoint.
    async def endpoint(
        body: SystemRequest, request: Request, api_key: ApiKey
    ) -> dict[str, Any]:
        credits = credits_for([key])
        assert_entitled(api_key, [key])
        assert_detail_allowed(api_key, body.detail)
        assert_has_credits(api_key, credits)

        started = time.perf_counter()
        payload = await compute_single(body.subject, key, body.detail)
        elapsed_ms = int((time.perf_counter() - started) * 1000)

        # Charged only now: a rejected input costs the client nothing.
        # The full public path, not the router suffix — a client correlating
        # their logs with ours must see the string they actually called.
        meter(request, api_key, f"/v1{path}", [key], credits, payload, elapsed_ms)
        payload["meta"]["credits_charged"] = credits
        payload["meta"]["credits_remaining"] = api_key.credits_remaining
        return payload

    endpoint.__name__ = f"{key}_chart"
    router.post(
        path,
        summary=f"{name} · {credits_for([key])} credit(s)",
        description=description,
        responses=_COMMON_RESPONSES,
    )(endpoint)


for _path, _key, _name, _description in _SYSTEMS:
    _register(_path, _key, _name, _description)


@router.post(
    "/profile/complete",
    tags=["bundle"],
    summary=f"All eight systems · {credits_for(ALL_SYSTEMS)} credits",
    description=(
        "Computes every requested system in one pass. Cheaper than calling the "
        "systems separately (6 credits instead of 9) because it shares the "
        "ephemeris work between them.\n\n"
        "**Partial success:** if one system fails, the others still return 200 "
        "and the failure is reported in `meta.errors[]`. A single awkward date "
        "should not cost the caller the other seven charts."
    ),
    responses=_COMMON_RESPONSES,
)
async def complete_profile(
    body: ProfileRequest, request: Request, api_key: ApiKey
) -> dict[str, Any]:
    systems = list(body.systems)
    credits = credits_for(systems)
    assert_entitled(api_key, systems)
    assert_detail_allowed(api_key, body.detail)
    assert_has_credits(api_key, credits)

    started = time.perf_counter()
    payload = await compute(body.subject, systems, body.detail)
    elapsed_ms = int((time.perf_counter() - started) * 1000)

    meter(request, api_key, "/v1/profile/complete", systems, credits, payload, elapsed_ms)
    payload["meta"]["credits_charged"] = credits
    payload["meta"]["credits_remaining"] = api_key.credits_remaining
    return payload


@router.post(
    "/transits/windows",
    tags=["transits"],
    summary=f"Transit windows · 1 credit per month scanned (max {MAX_TRANSIT_MONTHS})",
    description=(
        "Upcoming sign ingresses and exact transiting aspects to the natal "
        "chart, strongest first.\n\n"
        "**Priced by span, not per call.** The scan steps day by day, so "
        "`months` is both the range and the price: twelve months costs twelve "
        "credits. This is the only endpoint whose result changes with today's "
        "date, and the only one worth calling again for the same person.\n\n"
        "**Raise `max_windows` with `months`.** The list truncates to the cap, "
        "and the default of 20 is already reached around the twelve-month mark "
        "— a longer scan at the default cap costs more and returns the same "
        "list.\n\n"
        "Included in All Access and Business."
    ),
    responses=_COMMON_RESPONSES,
)
async def transit_windows(
    body: TransitRequest, request: Request, api_key: ApiKey
) -> dict[str, Any]:
    credits = credits_for_transits(body.months)
    assert_transits_allowed(api_key)
    assert_has_credits(api_key, credits)

    started = time.perf_counter()
    payload = await compute_transits(
        body.subject,
        months=body.months,
        start_date=body.start_date,
        max_windows=body.max_windows,
    )
    elapsed_ms = int((time.perf_counter() - started) * 1000)

    # `systems=[]` because transits are not one of the eight — the usage event
    # records the endpoint, and forcing a system name in would put a value in
    # the per-system breakdown that does not belong to any system.
    meter(request, api_key, "/v1/transits/windows", [], credits, payload, elapsed_ms)
    payload["meta"]["credits_charged"] = credits
    payload["meta"]["credits_remaining"] = api_key.credits_remaining
    return payload
