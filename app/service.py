"""The one path every calculation endpoint goes through.

Resolve the subject, check the cache, compute under the concurrency guard,
project to the requested detail level, store. Keeping this in one place means
the REST routers and the MCP tools cannot drift apart — they call the same
function, so a fix in caching or error handling lands in both at once.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any

from eldermind_core.core.reference import resolve_reference_date
from eldermind_core.detail import apply_detail
from eldermind_core.profile import ALL_SYSTEMS, Subject as EngineSubject, compute_profile
from eldermind_core.services.ephemeris import compute_transit_windows
from eldermind_core.services.geocoder import resolve_location_and_time

from app.cache import build_key, get_cache
from app.concurrency import run_calculation
from app.schemas import Subject, to_engine_subject


async def resolve_subject(subject: Subject) -> tuple[EngineSubject, dict[str, Any]]:
    """Turn a wire subject into an engine subject, geocoding if needed.

    Returns the engine subject plus the resolved location, which is echoed back
    so the client can see (and cache) what `birth_place` actually resolved to.
    """
    fields = to_engine_subject(subject)

    if subject.birth_place and (fields["latitude"] is None or not fields["timezone"]):
        # Network call, ~300 ms — off the event loop like any other slow work.
        resolved = await run_calculation(
            resolve_location_and_time,
            birth_place=subject.birth_place,
            local_date=subject.birth_date,
            local_time=subject.birth_time or _noon(),
        )
        fields["latitude"] = resolved.latitude
        fields["longitude"] = resolved.longitude
        fields["timezone"] = resolved.timezone

    engine_subject = EngineSubject(**fields)
    location = {
        "latitude": engine_subject.latitude,
        "longitude": engine_subject.longitude,
        "timezone": engine_subject.timezone,
        "resolved_from": subject.birth_place,
    }
    return engine_subject, location


def _noon():
    from datetime import time

    return time(12, 0)


async def compute(
    subject: Subject,
    systems: list[str] | None = None,
    detail: str = "standard",
) -> dict[str, Any]:
    """Compute the requested systems, cached, at the requested detail level.

    The cache stores the **full** payload and projects on read. One computation
    therefore serves all three detail levels, which roughly triples the
    effective hit rate compared to keying the cache on `detail`.
    """
    requested = list(systems) if systems else list(ALL_SYSTEMS)
    engine_subject, location = await resolve_subject(subject)

    key = build_key(
        "profile",
        {
            "birth_date": engine_subject.birth_date,
            "birth_time": engine_subject.effective_birth_time,
            "time_assumed": engine_subject.time_is_assumed,
            "latitude": engine_subject.latitude,
            "longitude": engine_subject.longitude,
            "timezone": engine_subject.timezone,
            "gender": engine_subject.gender,
            "full_name": engine_subject.full_name,
            "reference_date": resolve_reference_date(engine_subject.reference_date),
            "systems": sorted(requested),
        },
    )

    cache = get_cache()
    payload = await cache.get(key)
    cached = payload is not None

    if payload is None:
        result = await run_calculation(
            compute_profile, engine_subject, requested, strict=True
        )
        payload = result.to_dict()
        await cache.set(key, payload, cache.ttl_for(requested))

    projected = apply_detail(payload, detail)
    projected["meta"] = {
        **projected.get("meta", {}),
        "cached": cached,
        "detail": detail,
    }
    projected["subject"] = {
        "birth_date": engine_subject.birth_date.isoformat(),
        "birth_time": engine_subject.effective_birth_time.isoformat(),
        "birth_time_assumed": engine_subject.time_is_assumed,
        "resolved_location": location,
    }
    return projected


async def compute_transits(
    subject: Subject,
    months: int = 12,
    start_date: date | None = None,
    max_windows: int = 20,
) -> dict[str, Any]:
    """Scan forward for transit windows against the subject's natal chart.

    Two cached stages, deliberately separate. The natal chart goes through
    `compute()` like any other request, so a client who already pulled their
    Western chart pays no ephemeris cost twice and the entry is shared with
    every other endpoint. Only the scan itself — the part that is linear in
    `months` and the reason this call is priced by the month — is computed here.

    The scan runs under `run_calculation` for the usual reason, but it matters
    more here than anywhere else: at ~67 ms per month a 24-month scan is ~1.6 s
    of solid CPU, and the box has one core shared with the report worker and the
    frontend. Left on the event loop it would stall every other request in
    flight, not just this one.
    """
    scan_start = start_date or datetime.now(timezone.utc).date()

    # detail="full" because the projection would otherwise strip the planet
    # longitudes the scan needs. This is internal depth, not the caller's —
    # transits have no detail parameter, so no plan ceiling applies to it.
    natal = await compute(subject, ["western"], "full")
    western = natal.get("western") or {}

    key = build_key(
        "transits",
        {
            "subject": natal["subject"],
            "start_date": scan_start.isoformat(),
            "months": months,
            "max_windows": max_windows,
        },
    )

    cache = get_cache()
    windows = await cache.get(key)
    cached = windows is not None

    if windows is None:
        computed = await run_calculation(
            compute_transit_windows,
            natal_planets=western.get("planets") or [],
            start_date=scan_start,
            months=months,
            natal_ascendant=western.get("ascendant"),
            natal_midheaven=western.get("midheaven"),
            max_windows=max_windows,
        )
        # The cache stores dicts, so the list travels wrapped.
        windows = {"windows": computed}
        await cache.set(key, windows, cache.ttl_for(["transits"]))

    return {
        "meta": {
            **natal.get("meta", {}),
            # The natal chart may have been a hit while the scan was a miss.
            # Reporting the scan's own status is the honest answer, because the
            # scan is what the client paid per month for.
            "cached": cached,
            "scan": {
                "start_date": scan_start.isoformat(),
                "months": months,
                "max_windows": max_windows,
            },
        },
        "subject": natal["subject"],
        "transit_windows": windows["windows"],
    }


async def compute_single(
    subject: Subject, system: str, detail: str = "standard"
) -> dict[str, Any]:
    """Compute one system and return it beside its metadata.

    Gene Keys is a projection of the Human Design activations, so the engine
    computes that chart regardless; the caller still only pays for what they
    asked for and only sees what they asked for.
    """
    payload = await compute(subject, [system], detail)
    return {
        "meta": payload["meta"],
        "subject": payload["subject"],
        system: payload.get(system),
    }
