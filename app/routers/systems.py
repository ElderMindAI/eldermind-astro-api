"""The eight per-system endpoints plus the bundle (§3.2).

Each system gets its own route so usage can be metered and sold per system —
that was bloker B3. The handlers are deliberately thin: everything real happens
in `app.service`, which the MCP tools call too.
"""

from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, Request, Response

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
from app.errors import ApiError
from app.jobs import enqueue_transit_scan, fetch_job, mark_charged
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
        "Core vertices, the full octagram with inner points, heart points, the "
        "love-money line, karmic and wealth lines, Personal Destiny 40, the "
        "decade timeline and the current point of the 0-80 age ring. "
        "`detail: full` adds the whole ring (64 points, every 1.25 years). "
        "`lines.relationship` is deprecated since engine 1.1.0 — use `love_money`.",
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
    body: TransitRequest, request: Request, response: Response, api_key: ApiKey
) -> dict[str, Any]:
    credits = credits_for_transits(body.months)
    assert_transits_allowed(api_key)
    assert_has_credits(api_key, credits)

    # Handed to a separate worker process when one is available. See app.jobs
    # for why this endpoint alone is queued: 932 ms of CPU on a one-vCPU box
    # shared with a live shop, a report worker and someone else's service.
    job_id = enqueue_transit_scan(
        body.subject,
        months=body.months,
        start_date=body.start_date,
        max_windows=body.max_windows,
        key_id=api_key.key_id,
    )

    if job_id is None:
        # No queue configured (local runs and tests). Compute inline, exactly
        # as before — the endpoint's contract when it answers 200 is unchanged.
        started = time.perf_counter()
        payload = await compute_transits(
            body.subject,
            months=body.months,
            start_date=body.start_date,
            max_windows=body.max_windows,
        )
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        # `systems=[]` because transits are not one of the eight — the usage
        # event records the endpoint, and forcing a system name in would put a
        # value in the per-system breakdown that belongs to no system.
        meter(request, api_key, "/v1/transits/windows", [], credits, payload, elapsed_ms)
        payload["meta"]["credits_charged"] = credits
        payload["meta"]["credits_remaining"] = api_key.credits_remaining
        return payload

    response.status_code = 202
    return {
        "job_id": job_id,
        "status": "queued",
        "poll_url": f"/v1/jobs/{job_id}",
        "credits_reserved": credits,
        # Nothing has been charged yet, and saying so plainly is the point:
        # `record_call` bills after a successful calculation, never before.
        "credits_charged": 0,
        "credits_remaining": api_key.credits_remaining,
        "message": (
            "Skan tranzytow jest kosztowny (~1 s CPU na 12 miesiecy) i liczy sie "
            "w tle. Odpytaj poll_url; kredyty zostana pobrane dopiero przy "
            "odbiorze wyniku."
        ),
    }


@router.get(
    "/jobs/{job_id}",
    tags=["transits"],
    summary="Collect a queued transit scan",
    description=(
        "Status of a scan queued by `POST /v1/transits/windows`.\n\n"
        "While it runs: `202` with `status`. When it finishes: `200` with the "
        "full result — **and that is the call that charges the credits**, once. "
        "Polling a finished job again returns the same result free of charge.\n\n"
        "If the job failed, nothing is charged."
    ),
    responses=_COMMON_RESPONSES,
)
async def transit_job(
    job_id: str, request: Request, response: Response, api_key: ApiKey
) -> dict[str, Any]:
    job = fetch_job(job_id)
    if job is None:
        raise ApiError(
            "NOT_FOUND",
            "Nie ma takiego zadania albo jego wynik juz wygasl.",
        )

    # A job id is guessable enough that it must not be a capability on its own.
    if job.meta.get("key_id") != api_key.key_id:
        raise ApiError("NOT_FOUND", "Nie ma takiego zadania.")

    if job.is_failed:
        raise ApiError(
            "CALCULATION_ERROR",
            "Skan tranzytow nie powiodl sie. Nie pobrano kredytow.",
        )

    if not job.is_finished:
        response.status_code = 202
        return {"job_id": job_id, "status": job.get_status(), "poll_url": f"/v1/jobs/{job_id}"}

    payload = job.return_value()
    # Price is read back from what the worker actually scanned, not from what
    # the caller once asked for: the charge has to match the work delivered.
    months = (payload.get("meta", {}).get("scan") or {}).get("months") or 0
    credits = credits_for_transits(months)

    if mark_charged(job):
        # The duration the worker actually spent, not the time this poll took.
        elapsed = job.ended_at - job.started_at if job.ended_at and job.started_at else None
        meter(
            request,
            api_key,
            "/v1/transits/windows",
            [],
            credits,
            payload,
            int(elapsed.total_seconds() * 1000) if elapsed else 0,
        )
        payload["meta"]["credits_charged"] = credits
    else:
        payload["meta"]["credits_charged"] = 0

    payload["meta"]["credits_remaining"] = api_key.credits_remaining
    return payload
