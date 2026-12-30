"""MCP server — the same engine, exposed as tools for language models.

Mounted inside the same FastAPI process as the REST API and calling the same
`app.service` functions. One deploy, one cache, one implementation of the credit
and entitlement rules; MCP is a translation layer, not a second product.

The design decisions that matter here are about *models*, not about HTTP:

* **`detail: "summary"` by default.** A full profile is ~7 700 tokens. Handed to
  a model as a tool result it crowds out the conversation before the model has
  said anything. The summary is ~550 tokens and contains the conclusions a
  reader actually asks for. A model that needs more can ask for more.
* **`resolve_birth_data` is a separate tool.** A model has "Kraków", never
  52.23/21.01. Without an explicit geocoding step every flow stalls at the first
  question — so it is its own tool, free, and its description tells the model to
  call it first.
* **Readable names, not codes.** `"Manifesting Generator"`, not `"type_2"`. The
  model should not need a lookup table to describe what it received.
* **Errors carry instructions.** A 402 says "tell the user their quota is
  exhausted and point them at the pricing page — do not invent a result",
  because a model that receives a bare error code will otherwise hallucinate one.

Tool descriptions are written for a model deciding whether to call them, which
is a different genre from documentation written for a human reading a reference.
"""

from __future__ import annotations

import functools
import inspect
import json
import time
import typing
from datetime import date
from typing import Any, Literal

from mcp.server import MCPServer

from eldermind_core import ENGINE_VERSION
from eldermind_core.core.errors import EldermindCoreError
from eldermind_core.knowledge import AVAILABLE, load as load_knowledge
from eldermind_core.profile import (
    ALL_SYSTEMS,
    MAX_TRANSIT_MONTHS,
    credits_for,
    credits_for_transits,
)

from app.auth import (
    ApiKeyRecord,
    assert_detail_allowed,
    assert_entitled,
    assert_has_credits,
    assert_transits_allowed,
)
from app.concurrency import run_calculation
from app.dependencies import new_request_id, record_call
from app.errors import ApiError
from app.jobs import await_transit_scan as _await_transit_scan
from app.schemas import Subject as SubjectModel
from app.service import compute_single, compute as compute_bundle, compute_transits

DetailLevel = Literal["summary", "standard", "full"]

INSTRUCTIONS = """
Eldermind Astro Engine — eight esoteric systems computed deterministically on
the Swiss Ephemeris.

Available: Western astrology, Vedic astrology (Jyotish), Human Design, Gene Keys,
the Matrix of Destiny, BaZi (Four Pillars), Pythagorean numerology and the
draconic chart. Plus Animal Design for dogs, cats and horses.

How to use these tools well:

1. If the user gives a place name rather than coordinates, call
   `resolve_birth_data` first. Every chart tool needs latitude, longitude and an
   IANA timezone.
2. If the question touches more than two systems, call `get_complete_profile`
   once instead of several single-system tools. It is cheaper and faster.
3. Results default to a compact summary. Ask for `detail="standard"` only when
   the user wants specific positions, and `detail="full"` only for whole
   historical tables (the 100-year Dasha timeline, the Da Yun luck pillars).
   `detail="full"` is not part of the free plan; if it is refused, retry at
   `standard` rather than telling the user the chart is unavailable.
3a. `get_transit_windows` answers *when*, the other tools answer *what*. It is
   the only one priced by span — one credit per month scanned — so ask for the
   range the question needs and no more. It is also the only one whose answer
   changes tomorrow, so a cached natal chart does not make it free.
4. If a result carries `warnings`, relay them. An unknown birth time genuinely
   makes the Ascendant, the houses and the Moon unreliable, and the user
   deserves to know that rather than being given false precision.

These are calculations, not predictions. Report what the systems say; do not
present it as a statement about what will happen.
""".strip()


def _subject(
    birth_date: str,
    birth_time: str | None,
    latitude: float | None,
    longitude: float | None,
    timezone: str | None,
    birth_place: str | None = None,
    gender: str | None = None,
    full_name: str | None = None,
    reference_date: str | None = None,
) -> SubjectModel:
    """Build and validate a subject, turning validation failures into readable text."""
    try:
        return SubjectModel(
            birth_date=birth_date,
            birth_time=birth_time,
            birth_time_unknown=birth_time is None,
            latitude=latitude,
            longitude=longitude,
            timezone=timezone,
            birth_place=birth_place,
            gender=gender,
            full_name=full_name,
            reference_date=reference_date,
        )
    except Exception as exc:
        raise ApiError("INVALID_REQUEST", str(exc)) from exc


def _render(payload: dict[str, Any]) -> str:
    """Serialise a tool result.

    JSON rather than prose: the model reads structure more reliably than a
    paragraph, and the field names carry meaning the summary depends on.
    """
    return json.dumps(payload, ensure_ascii=False, indent=1, default=str)


def build_mcp_server(api_key_resolver, request_id_resolver=new_request_id) -> MCPServer:
    """Construct the MCP server.

    Args:
        api_key_resolver: Callable returning the `ApiKeyRecord` for the current
            request. Injected rather than imported so the HTTP transport can
            read the bearer token while the stdio transport uses a fixed key —
            the tools themselves never learn which transport they are on.
        request_id_resolver: Callable returning the id to stamp on usage events.
            Injected for the same reason: over HTTP it is the id of the request
            the tool call arrived on, over stdio there is no request and a fresh
            id is minted per call.
    """
    server = MCPServer(
        name="eldermind-astro",
        title="Eldermind Astro Engine",
        version=ENGINE_VERSION,
        instructions=INSTRUCTIONS,
        website_url="https://eldermind.io/api",
    )

    def tool(**options: Any):
        """`server.tool`, but with failures rendered as text the model can act on.

        An exception escaping a tool surfaces as an opaque protocol error, and a
        model that receives one tends to invent a plausible answer instead. Every
        tool therefore returns a readable explanation on failure — including what
        the model should tell the user.
        """

        def decorator(func):
            @functools.wraps(func)
            async def safe(*args: Any, **kwargs: Any) -> str:
                try:
                    return await func(*args, **kwargs)
                except Exception as exc:  # noqa: BLE001 - the model must see why
                    return render_engine_error(exc)

            # `from __future__ import annotations` leaves every annotation as a
            # string. The SDK builds each tool's JSON schema from the signature,
            # so the types must be resolved here — otherwise `Literal[...]`
            # reaches Pydantic as unevaluated text and schema generation fails.
            safe.__signature__ = inspect.signature(func, eval_str=True)
            safe.__annotations__ = typing.get_type_hints(func)
            return server.tool(**options)(safe)

        return decorator

    async def _guard(
        systems: list[str], detail: str | None = None
    ) -> tuple[ApiKeyRecord, int]:
        """The same checks the REST routers run, in the same order.

        `detail` is optional because two tools here compute nothing —
        `get_usage` and `lookup_knowledge` have no payload depth to gate.
        """
        record: ApiKeyRecord = api_key_resolver()
        credits = credits_for(systems)
        assert_entitled(record, systems)
        if detail is not None:
            assert_detail_allowed(record, detail)
        assert_has_credits(record, credits)
        return record, credits

    def _meter(
        record: ApiKeyRecord,
        tool_name: str,
        credits: int,
        started: float,
        system: str | None = None,
        cached: bool = False,
    ) -> None:
        """Charge and record one tool call.

        Every tool goes through here, including the free ones. Until phase 8 the
        MCP tools charged credits but wrote no usage event, so "share of traffic
        over MCP" — the number §6.5 calls the one that decides where to invest —
        read zero however busy the connector was.

        `endpoint` keeps the tool name rather than a route: the console shows one
        table with `/v1/...` rows beside `mcp:...` rows, and the channel column
        says which is which.
        """
        record_call(
            record,
            endpoint=f"mcp:{tool_name}",
            system=system,
            credits=credits,
            cached=cached,
            duration_ms=int((time.perf_counter() - started) * 1000),
            request_id=request_id_resolver(),
            channel="mcp",
        )

    async def _run_system(
        system: str, subject: SubjectModel, detail: str, tool_name: str
    ) -> str:
        started = time.perf_counter()
        record, credits = await _guard([system], detail)
        payload = await compute_single(subject, system, detail)
        _meter(
            record,
            tool_name,
            credits,
            started,
            system=system,
            cached=bool(payload.get("meta", {}).get("cached")),
        )
        payload["meta"]["credits_charged"] = credits
        payload["meta"]["credits_remaining"] = record.credits_remaining
        return _render(payload)

    # ---------------------------------------------------------------- tools

    @tool(
        name="resolve_birth_data",
        title="Resolve a place name to coordinates",
        description=(
            "Convert a birth place name into latitude, longitude and IANA "
            "timezone. CALL THIS FIRST whenever the user gives a city or country "
            "instead of coordinates — every chart tool requires coordinates and "
            "a timezone, and guessing them produces a wrong chart. Free."
        ),
    )
    async def resolve_birth_data(place: str) -> str:
        from datetime import date, time as _time

        from eldermind_core.services.geocoder import resolve_location_and_time

        started = time.perf_counter()
        # Free, but not anonymous. Before phase 8 this tool never resolved a key
        # at all, which made the endpoint an open geocoding proxy for anyone who
        # knew the URL — and left the first call of nearly every MCP session out
        # of the traffic figures.
        record, _ = await _guard([])
        resolved = await run_calculation(
            resolve_location_and_time,
            birth_place=place,
            local_date=date(2000, 1, 1),
            local_time=_time(12, 0),
        )
        _meter(record, "resolve_birth_data", 0, started)
        return _render(
            {
                "query": place,
                "latitude": resolved.latitude,
                "longitude": resolved.longitude,
                "timezone": resolved.timezone,
            }
        )

    @tool(
        name="get_planetary_positions",
        title="Planetary positions at a moment",
        description=(
            "Positions of the Sun, Moon, planets and lunar nodes at any date and "
            "time, optionally with the Ascendant, Midheaven and house cusps. "
            "Use for questions about the CURRENT or a HISTORICAL sky — it needs "
            "no birth data. 1 credit."
        ),
    )
    async def get_planetary_positions(
        datetime_utc: str,
        latitude: float | None = None,
        longitude: float | None = None,
        zodiac: Literal["tropical", "sidereal", "draconic"] = "tropical",
    ) -> str:
        from app.routers.tools import _parse_instant, _positions

        started = time.perf_counter()
        record, _ = await _guard([])
        assert_has_credits(record, 1)
        result = await run_calculation(
            _positions,
            _parse_instant(datetime_utc),
            None,
            zodiac,
            latitude,
            longitude,
            "placidus",
        )
        _meter(record, "get_planetary_positions", 1, started)
        return _render(result)

    def _register_system_tool(
        system: str, tool_name: str, title: str, description: str
    ) -> None:
        async def chart_tool(
            birth_date: str,
            birth_time: str | None = None,
            latitude: float | None = None,
            longitude: float | None = None,
            timezone: str | None = None,
            birth_place: str | None = None,
            gender: Literal["male", "female"] | None = None,
            full_name: str | None = None,
            reference_date: str | None = None,
            detail: DetailLevel = "summary",
        ) -> str:
            subject = _subject(
                birth_date, birth_time, latitude, longitude, timezone,
                birth_place, gender, full_name, reference_date,
            )
            return await _run_system(system, subject, detail, tool_name)

        chart_tool.__name__ = tool_name
        tool(name=tool_name, title=title, description=description)(chart_tool)

    _register_system_tool(
        "western", "get_western_chart", "Western natal chart",
        "Tropical natal chart: planetary positions by sign and house, Placidus "
        "house cusps, Ascendant, Midheaven and Ptolemaic aspects. 1 credit.",
    )
    _register_system_tool(
        "vedic", "get_vedic_chart", "Vedic chart (Jyotish)",
        "Jyotish: sidereal Lahiri positions, the 27 nakshatras with padas, the "
        "current Vimshottari Dasha and antardasha, Sade Sati status and the "
        "Avakahada Chakra. Use for questions about Indian astrology or about "
        "life periods. 2 credits.",
    )
    _register_system_tool(
        "human_design", "get_human_design", "Human Design chart",
        "Human Design: aura type, strategy, inner authority, profile, definition, "
        "defined and open centres, channels, gates and the incarnation cross. "
        "The Design moment is solved exactly rather than approximated as 88 days "
        "before birth. 1 credit.",
    )
    _register_system_tool(
        "gene_keys", "get_gene_keys", "Gene Keys profile",
        "Hologenetic profile: the Activation sequence (Life's Work, Evolution, "
        "Radiance, Purpose), plus the Venus and Pearl sequences. 1 credit.",
    )
    _register_system_tool(
        "matrix", "get_matrix_of_destiny", "Matrix of Destiny",
        "Matrix of Destiny: the core vertices with their arcana, Personal "
        "Destiny 40, the decade timeline and the point of the age ring in force "
        "now (one every 1.25 years, with the date the next one starts). "
        "detail='standard' adds the full octagram with its inner points and the "
        "love-money line; detail='full' adds the whole 0-80 age ring (64 points). "
        "1 credit.",
    )
    _register_system_tool(
        "bazi", "get_bazi", "BaZi Four Pillars",
        "BaZi (Chinese Four Pillars): the four pillars with stems and branches, "
        "the Day Master, the Ten Gods, the five-element balance, the Useful God "
        "and the Da Yun luck pillars. Supply gender — it decides the direction "
        "of the luck pillars. 1 credit.",
    )
    _register_system_tool(
        "numerology", "get_numerology", "Pythagorean numerology",
        "Life Path, Day Number and Personal Year from the birth date; Expression, "
        "Soul Urge, Personality and Maturity additionally require full_name. "
        "Master numbers 11, 22 and 33 are preserved. 1 credit.",
    )
    _register_system_tool(
        "draconic", "get_draconic_chart", "Draconic chart",
        "The draconic chart: the zodiac rotated so that 0° Aries falls on the "
        "True North Node. Used for questions about soul purpose. 1 credit.",
    )

    @tool(
        name="get_complete_profile",
        title="All eight systems at once",
        description=(
            "Computes every requested system in a single call. USE THIS when the "
            "question touches more than two systems — it costs 6 credits instead "
            "of the 9 the systems cost separately, and it is faster because the "
            "ephemeris work is shared.\n\n"
            "If one system fails, the others still return; the failure appears in "
            "meta.errors. 6 credits for all eight."
        ),
    )
    async def get_complete_profile(
        birth_date: str,
        birth_time: str | None = None,
        latitude: float | None = None,
        longitude: float | None = None,
        timezone: str | None = None,
        birth_place: str | None = None,
        gender: Literal["male", "female"] | None = None,
        full_name: str | None = None,
        reference_date: str | None = None,
        systems: list[str] | None = None,
        detail: DetailLevel = "summary",
    ) -> str:
        subject = _subject(
            birth_date, birth_time, latitude, longitude, timezone,
            birth_place, gender, full_name, reference_date,
        )
        started = time.perf_counter()
        requested = list(systems) if systems else list(ALL_SYSTEMS)
        record, credits = await _guard(requested, detail)
        payload = await compute_bundle(subject, requested, detail)
        _meter(
            record,
            "get_complete_profile",
            credits,
            started,
            # No single system owns a bundle row; the same rule REST follows.
            system=requested[0] if len(requested) == 1 else None,
            cached=bool(payload.get("meta", {}).get("cached")),
        )
        payload["meta"]["credits_charged"] = credits
        payload["meta"]["credits_remaining"] = record.credits_remaining
        return _render(payload)

    @tool(
        name="get_transit_windows",
        title="Upcoming transit windows",
        description=(
            "Sign ingresses and exact transiting aspects to the natal chart, "
            "strongest first. USE THIS when the question is about timing — what "
            "is coming, when a period ends, whether now is a good moment — and "
            "NOT for what someone is like, which is a natal question.\n\n"
            "Costs 1 credit per month scanned, so ask for the span the question "
            "actually needs: 'the next few months' is 3, not 24. If you do scan "
            "far ahead, raise max_windows too — the list truncates at the cap, "
            "and the default of 20 is already reached around twelve months.\n\n"
            "Included in All Access and Business. If it is refused, say so "
            "plainly and do not answer the timing question from the natal chart "
            "instead."
        ),
    )
    async def get_transit_windows(
        birth_date: str,
        birth_time: str | None = None,
        latitude: float | None = None,
        longitude: float | None = None,
        timezone: str | None = None,
        birth_place: str | None = None,
        gender: Literal["male", "female"] | None = None,
        full_name: str | None = None,
        start_date: str | None = None,
        months: int = 12,
        max_windows: int = 20,
    ) -> str:
        subject = _subject(
            birth_date, birth_time, latitude, longitude, timezone,
            birth_place, gender, full_name, None,
        )
        started = time.perf_counter()
        record: ApiKeyRecord = api_key_resolver()
        # Range checked here as well as in the REST schema: an MCP call never
        # passes through the pydantic model, so without this a model could ask
        # for 600 months and hold the single vCPU for forty seconds.
        if not 1 <= months <= MAX_TRANSIT_MONTHS:
            raise ApiError(
                "INVALID_REQUEST",
                f"months must be between 1 and {MAX_TRANSIT_MONTHS}.",
            )
        if not 5 <= max_windows <= 100:
            raise ApiError("INVALID_REQUEST", "max_windows must be between 5 and 100.")

        credits = credits_for_transits(months)
        assert_transits_allowed(record)
        assert_has_credits(record, credits)

        # Queued like the REST route — the CPU cost is the same wherever the
        # call comes from — but **awaited here**. A chat model cannot poll: it
        # would have to decide to call a second tool, and a conversation that
        # ends with "your job id is abc123" is a worse product than one that
        # waits two seconds. The queue still does its job, which is keeping the
        # scan out of the API process and serialised against other scans.
        payload = await _await_transit_scan(
            subject,
            months=months,
            start_date=date.fromisoformat(start_date) if start_date else None,
            max_windows=max_windows,
            key_id=record.key_id,
        )
        _meter(
            record,
            "get_transit_windows",
            credits,
            started,
            cached=bool(payload.get("meta", {}).get("cached")),
        )
        payload["meta"]["credits_charged"] = credits
        payload["meta"]["credits_remaining"] = record.credits_remaining
        return _render(payload)

    @tool(
        name="get_animal_design",
        title="Animal Design for a pet",
        description=(
            "Animal Design for a dog, cat or horse — a 15-gate mammalian system. "
            "Unlike the human chart, the Design moment is computed from the Moon. "
            "2 credits."
        ),
    )
    async def get_animal_design(
        birth_date: str,
        birth_time: str,
        timezone: str,
        species: Literal["dog", "cat", "horse", "other"] = "dog",
    ) -> str:
        from datetime import date as _date, time as _time

        from eldermind_core.services.animal_design import (
            compute_animal_design_from_birth,
        )

        started = time.perf_counter()
        record, _ = await _guard([])
        assert_has_credits(record, 2)
        result = await run_calculation(
            compute_animal_design_from_birth,
            birth_date=_date.fromisoformat(birth_date),
            birth_time=_time.fromisoformat(birth_time),
            timezone_name=timezone,
        )
        _meter(record, "get_animal_design", 2, started, system="animal_design")
        return _render({"species": species, "animal_design": result})

    @tool(
        name="lookup_knowledge",
        title="Look up a description",
        description=(
            "Read the description of a specific Human Design gate, channel, line, "
            "centre, type, authority or profile, or of a Gene Key. Use after a "
            "chart tool when the user asks what one of the returned items means. "
            f"Sets: {', '.join(sorted(AVAILABLE))}. 1 credit."
        ),
    )
    async def lookup_knowledge(knowledge_set: str, key: str) -> str:
        started = time.perf_counter()
        record, _ = await _guard([])
        assert_has_credits(record, 1)

        if knowledge_set not in AVAILABLE:
            raise ApiError(
                "UNKNOWN_KNOWLEDGE_KEY",
                f"Unknown set {knowledge_set!r}. Available: {', '.join(sorted(AVAILABLE))}.",
            )
        entries = load_knowledge(knowledge_set)
        if key not in entries:
            sample = ", ".join(list(entries)[:8])
            raise ApiError(
                "UNKNOWN_KNOWLEDGE_KEY",
                f"No entry {key!r} in {knowledge_set!r}. Keys look like: {sample}.",
            )
        _meter(record, "lookup_knowledge", 1, started, system=knowledge_set)
        return _render({"set": knowledge_set, "key": key, "entry": entries[key]})

    @tool(
        name="get_usage",
        title="Credit balance",
        description=(
            "How many credits remain on the current key. Call this if a request "
            "was refused for lack of credits, so you can tell the user precisely "
            "where they stand. Free."
        ),
    )
    async def get_usage() -> str:
        # Not metered, and neither is `/v1/meta/usage` on the REST side. This
        # answers a question about the account rather than doing work on its
        # behalf; recording it would make every check of the recent-calls list
        # add a row to the recent-calls list. The rule is the same on both
        # channels, so the MCP share stays a comparison of like with like.
        record: ApiKeyRecord = api_key_resolver()
        return _render(
            {
                "plan": record.plan,
                "credits_limit": record.credits_limit,
                "credits_used": record.credits_used,
                "credits_remaining": record.credits_remaining,
                "rate_limit_rpm": record.rate_limit_rpm,
            }
        )

    # ------------------------------------------------------------ resources

    @server.resource(
        "eldermind://systems",
        name="System catalogue",
        description="Every available system, what it returns and what it costs.",
        mime_type="application/json",
    )
    async def systems_resource() -> str:
        from app.routers.tools import _SYSTEM_DESCRIPTIONS

        return _render(
            {
                "engine_version": ENGINE_VERSION,
                "systems": [
                    {
                        "key": key,
                        "credits": credits_for([key]),
                        "description": _SYSTEM_DESCRIPTIONS[key],
                    }
                    for key in ALL_SYSTEMS
                ],
                "bundle_credits": credits_for(ALL_SYSTEMS),
                "detail_levels": ["summary", "standard", "full"],
            }
        )

    @server.resource(
        "eldermind://methodology",
        name="Methodology",
        description="How the numbers are produced, and where they stop being reliable.",
        mime_type="text/markdown",
    )
    async def methodology_resource() -> str:
        return METHODOLOGY

    # -------------------------------------------------------------- prompts

    @server.prompt(
        name="natal_reading",
        title="Full natal reading",
        description="Read one person across all eight systems and find the through-line.",
    )
    async def natal_reading(
        birth_date: str, birth_place: str, birth_time: str = ""
    ) -> str:
        return (
            f"Prepare a natal reading for someone born on {birth_date}"
            f"{f' at {birth_time}' if birth_time else ' (birth time unknown)'} "
            f"in {birth_place}.\n\n"
            "Steps:\n"
            "1. Call `resolve_birth_data` for the coordinates and timezone.\n"
            "2. Call `get_complete_profile` once — do not call the systems "
            "separately.\n"
            "3. Look for what several systems agree on. A theme that appears in "
            "Human Design, BaZi and the Vedic chart independently is worth more "
            "than any single striking detail.\n"
            "4. Name the contradictions too. Where systems disagree, say so "
            "rather than smoothing it over.\n"
            "5. If `warnings` are present, state the limitation plainly before "
            "the reading, not as a footnote after it.\n\n"
            "Write for someone who has never heard of these systems. Explain "
            "every term the first time it appears. Describe what the systems say, "
            "not what will happen."
        )

    @server.prompt(
        name="timing_advice",
        title="Timing question",
        description="Answer a 'when' question using the time-based systems.",
    )
    async def timing_advice(birth_date: str, birth_place: str, question: str) -> str:
        return (
            f"The user asks: {question}\n\n"
            f"Born {birth_date} in {birth_place}.\n\n"
            "Use the systems that actually carry time: the Vimshottari Dasha and "
            "Sade Sati from the Vedic chart, the Da Yun luck pillars from BaZi, "
            "the Personal Year from numerology, and the decade from the Matrix.\n"
            "Call `get_complete_profile` with "
            "`systems=['vedic','bazi','numerology','matrix']` and "
            "`detail='standard'`.\n\n"
            "Give the user the periods with their dates and say what each system "
            "associates with them. Be explicit that these are traditional "
            "interpretive frameworks, not forecasts — and do not let the framing "
            "of the question push you into predicting an outcome."
        )

    @server.prompt(
        name="compatibility_brief",
        title="Compare two people",
        description="Compare two charts across systems.",
    )
    async def compatibility_brief(
        first_birth_date: str,
        first_birth_place: str,
        second_birth_date: str,
        second_birth_place: str,
    ) -> str:
        return (
            f"Compare two people:\n"
            f"  A: born {first_birth_date} in {first_birth_place}\n"
            f"  B: born {second_birth_date} in {second_birth_place}\n\n"
            "Resolve both places, then call `get_complete_profile` once per "
            "person.\n\n"
            "Compare where comparison is meaningful: Human Design types and "
            "authorities (how each decides), BaZi element balance (what each "
            "brings and lacks), Vedic Moon signs and nakshatras, numerology Life "
            "Paths.\n\n"
            "Describe differences as differences, not as problems. Two people "
            "with opposite element balances are not incompatible — write about "
            "what each would need to understand about the other."
        )

    return server


METHODOLOGY = """
# Eldermind Astro Engine — methodology

**Ephemeris.** Swiss Ephemeris (`pyswisseph 2.10.3.2`), geocentric positions,
computed locally. No third-party astrology API is involved in any result.

**Determinism.** Every calculation is a pure function of its inputs. Pin
`reference_date` and the same subject returns the same numbers indefinitely.
23 golden fixtures fail the build if any number moves.

**Human Design.** The Design moment is the exact solution of "the Sun 88° before
birth", found by Newton-Raphson — not the 88-day approximation many calculators
use. Wheel: Rave Mandala from gate 41 at 302.0° (02° Aquarius); a gate spans
5.625°, a line 0.9375°. Earth = Sun + 180°. The node is the True Node.

**Vedic.** Lahiri (Chitra Paksha) ayanamsa, Whole Sign houses, 27 nakshatras
with padas. Vimshottari Dasha projected over 100 years with antardashas.
Sade Sati located by searching Saturn's actual sign ingresses, not by
approximating 2.5 years per sign.

**BaZi.** The year and month pillars change at the moment of their solar term
(Jie): the year at Li Chun, when the Sun reaches 315°, not at the Chinese New
Year, each month at the next 30° (Swiss Ephemeris). Day and hour pillars follow
the true solar time of the birth place (UT, longitude, equation of time), the day
changing at 23:00 of that time; `pillar_time` shows it. Da Yun direction follows
the year pillar polarity and gender; if gender is not supplied, the forward
direction is assumed and the response says so.

**Western.** Placidus houses, Ptolemaic aspects within an 8° orb.

## Where the numbers stop being reliable

- **No birth time.** 12:00 local is assumed. The Ascendant, the house cusps, the
  BaZi hour pillar and the Moon's position become unreliable. Always flagged in
  `warnings`.
- **Beyond the polar circles.** Placidus is mathematically undefined past roughly
  66.5° latitude — the diurnal arc does not divide. The Western chart returns an
  error there; the Vedic chart still works, because Whole Sign is defined
  everywhere.
- **Daylight-saving transitions.** A local time inside a spring gap never
  happened; one inside an autumn overlap happened twice. Both are refused rather
  than silently resolved to a guess.
- **Date range.** 1800-01-01 to 2200-12-31. Outside it the engine refuses rather
  than returning a number nobody has validated.
""".strip()


def render_engine_error(exc: Exception) -> str:
    """Turn an exception into something a model can act on.

    A bare error code makes a model invent a plausible chart instead. Each of
    these says what went wrong AND what to do about it.
    """
    if isinstance(exc, ApiError):
        payload = {"error": exc.code, "message": exc.message, **exc.extra}
    elif isinstance(exc, EldermindCoreError):
        payload = {"error": exc.code, "message": exc.message, "field": exc.field}
    else:
        payload = {"error": "CALCULATION_ERROR", "message": str(exc)}
    return _render(payload)
