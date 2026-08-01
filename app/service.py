"""The one path every calculation endpoint goes through.

Resolve the subject, check the cache, compute under the concurrency guard,
project to the requested detail level, store. Keeping this in one place means
the REST routers and the MCP tools cannot drift apart — they call the same
function, so a fix in caching or error handling lands in both at once.
"""

from __future__ import annotations

from typing import Any

from eldermind_core.core.reference import resolve_reference_date
from eldermind_core.detail import apply_detail
from eldermind_core.profile import ALL_SYSTEMS, Subject as EngineSubject, compute_profile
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
            birth_date=subject.birth_date,
            birth_time=subject.birth_time or _noon(),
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
