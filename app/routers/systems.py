"""The eight per-system endpoints plus the bundle (§3.2).

Each system gets its own route so usage can be metered and sold per system —
that was bloker B3. The handlers are deliberately thin: everything real happens
in `app.service`, which the MCP tools call too.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter

from eldermind_core.profile import ALL_SYSTEMS, credits_for

from app.schemas import ErrorResponse, ProfileRequest, SystemRequest
from app.service import compute, compute_single

router = APIRouter(prefix="/v1", tags=["systems"])

_COMMON_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {"model": ErrorResponse, "description": "Malformed request"},
    401: {"model": ErrorResponse, "description": "Missing or invalid API key"},
    422: {"model": ErrorResponse, "description": "Input rejected (timezone, DST, date range)"},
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
    async def endpoint(request: SystemRequest) -> dict[str, Any]:
        return await compute_single(request.subject, key, request.detail)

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
async def complete_profile(request: ProfileRequest) -> dict[str, Any]:
    payload = await compute(request.subject, list(request.systems), request.detail)
    payload["meta"]["credits_charged"] = credits_for(request.systems)
    return payload
