"""Tests for the MCP surface.

These check the things that make an MCP server usable by a model rather than
merely protocol-valid: that the summary is small, that the tool descriptions
tell the model when to call them, that failures come back as readable text
instead of protocol errors, and that the same credit and entitlement rules apply
as over REST.
"""

from __future__ import annotations

import json

import pytest

pytest.importorskip("mcp", reason="MCP SDK not installed")

from app.auth import KeyStore, get_store  # noqa: E402
from app.mcp_server import build_mcp_server  # noqa: E402

from tests.conftest import REFERENCE_DATE  # noqa: E402

BIRTH = {
    "birth_date": "1993-09-01",
    "birth_time": "14:30",
    "latitude": 52.2297,
    "longitude": 21.0122,
    "timezone": "Europe/Warsaw",
    "gender": "male",
    "reference_date": REFERENCE_DATE,
}


@pytest.fixture
def key(store: KeyStore):
    return next(iter(store._by_lookup.values()))


@pytest.fixture
def server(key):
    return build_mcp_server(lambda: key)


async def call(server, name: str, arguments: dict) -> dict:
    """Invoke a tool and parse its JSON payload.

    `call_tool` returns a `CallToolResult` whose `content` is the list of blocks
    a model would receive — the tools here always emit exactly one text block.
    """
    result = await server.call_tool(name, arguments)
    return json.loads(result.content[0].text)


# --- Catalogue -------------------------------------------------------------


async def test_advertises_the_planned_toolset(server) -> None:
    tools = await server.list_tools()
    names = {tool.name for tool in tools}

    assert names == {
        "resolve_birth_data",
        "get_planetary_positions",
        "get_western_chart",
        "get_vedic_chart",
        "get_human_design",
        "get_gene_keys",
        "get_matrix_of_destiny",
        "get_bazi",
        "get_numerology",
        "get_draconic_chart",
        "get_complete_profile",
        "get_transit_windows",
        "get_animal_design",
        "lookup_knowledge",
        "get_usage",
    }


async def test_descriptions_tell_the_model_when_to_call(server) -> None:
    """A description is a prompt, not documentation — it steers tool choice."""
    tools = {tool.name: tool.description or "" for tool in await server.list_tools()}

    # The geocoding step is the one every flow dies without.
    assert "CALL THIS FIRST" in tools["resolve_birth_data"]
    # The bundle has to advertise why it beats eight separate calls.
    assert "USE THIS" in tools["get_complete_profile"]
    assert "6 credits instead" in tools["get_complete_profile"]
    # Cost belongs in the description; the model is choosing on the user's behalf.
    for name, description in tools.items():
        if name not in {"resolve_birth_data", "get_usage"}:
            assert "credit" in description.lower(), f"{name} does not state its cost"


async def test_every_tool_has_a_schema(server) -> None:
    for tool in await server.list_tools():
        assert tool.input_schema["type"] == "object"


async def test_transit_tool_is_priced_by_span_and_gated_like_rest(store) -> None:
    """MCP is a translation layer, not a second product: same price, same gate.

    Worth its own test because the MCP path never touches the pydantic schema
    that bounds `months` on the REST side — the check has to be repeated in the
    tool, or a model could ask for fifty years and hold the single vCPU.
    """
    # The transit tool takes no reference_date: it scans forward from
    # start_date, so a natal reference point would mean nothing to it.
    birth = {k: v for k, v in BIRTH.items() if k != "reference_date"}

    _, paid = store.create(plan="all_access")
    server = build_mcp_server(lambda: paid)
    before = paid.credits_remaining

    payload = await call(server, "get_transit_windows", {**birth, "months": 4})
    assert payload["meta"]["credits_charged"] == 4
    assert before - paid.credits_remaining == 4

    excess = await call(server, "get_transit_windows", {**birth, "months": 600})
    assert excess["error"] == "INVALID_REQUEST"

    _, free = store.create(plan="free")
    free_server = build_mcp_server(lambda: free)
    remaining = free.credits_remaining

    refused = await call(free_server, "get_transit_windows", birth)
    assert refused["error"] == "TRANSITS_NOT_ENTITLED"
    assert free.credits_remaining == remaining, "a refusal must not be charged"


async def test_resources_and_prompts_are_published(server) -> None:
    resources = {str(r.uri) for r in await server.list_resources()}
    assert resources == {"eldermind://systems", "eldermind://methodology"}

    prompts = {p.name for p in await server.list_prompts()}
    assert prompts == {"natal_reading", "timing_advice", "compatibility_brief"}


async def test_methodology_states_its_limits(server) -> None:
    """Credibility comes from naming where the numbers stop being reliable."""
    content = await server.read_resource("eldermind://methodology")
    text = list(content)[0].content

    assert "Newton-Raphson" in text
    assert "polar circles" in text
    assert "No birth time" in text


# --- Tool behaviour --------------------------------------------------------


async def test_single_system_tool_returns_a_summary(server) -> None:
    payload = await call(server, "get_human_design", BIRTH)

    assert payload["human_design"]["type"] == "Manifesting Generator"
    assert payload["meta"]["credits_charged"] == 1


async def test_summary_is_the_default_and_is_small(server) -> None:
    """Bloker B6: the default must not swallow the model's context."""
    summary = await call(server, "get_complete_profile", BIRTH)
    full = await call(server, "get_complete_profile", {**BIRTH, "detail": "full"})

    assert summary["meta"]["detail"] == "summary"
    assert len(json.dumps(summary)) < len(json.dumps(full)) / 5


async def test_matrix_tool_returns_the_age_ring_by_level(server) -> None:
    """Engine 1.1.0: summary has the current ring point, full the whole ring."""
    summary = (await call(server, "get_matrix_of_destiny", BIRTH))["matrix"]
    # 2026-07-31 is 32.9 years after 1993-09-01: the segment opened at 32.5.
    assert summary["current_point"]["arcana"] == 12
    assert summary["current_point"]["start_date"] == "2026-03-01"
    assert summary["next_point"]["start_date"] == "2027-06-01"
    assert "age_ring" not in summary

    standard = (await call(server, "get_matrix_of_destiny", {**BIRTH, "detail": "standard"}))["matrix"]
    assert standard["love_money"] == {"love": 8, "mid": 20, "money": 7}
    assert standard["octagram"]["top_right"]["value"] == 4
    assert "age_ring" not in standard

    full = (await call(server, "get_matrix_of_destiny", {**BIRTH, "detail": "full"}))["matrix"]
    assert len(full["age_ring"]) == 64


async def test_summary_uses_names_a_model_can_read(server) -> None:
    payload = await call(server, "get_complete_profile", BIRTH)

    assert payload["human_design"]["type"] == "Manifesting Generator"
    assert payload["bazi"]["day_master"] == "Yi (Yin Wood)"
    assert payload["vedic"]["current_mahadasha"]["lord"] == "Saturn"


async def test_bundle_charges_the_discounted_rate(server) -> None:
    payload = await call(server, "get_complete_profile", BIRTH)
    assert payload["meta"]["credits_charged"] == 6


async def test_system_selection_is_honoured(server) -> None:
    payload = await call(
        server, "get_complete_profile", {**BIRTH, "systems": ["bazi", "numerology"]}
    )

    assert "bazi" in payload
    assert "vedic" not in payload
    assert payload["meta"]["credits_charged"] == 2


async def test_planetary_positions_need_no_birth_data(server) -> None:
    payload = await call(
        server, "get_planetary_positions", {"datetime_utc": "2026-07-31T14:30:00Z"}
    )
    assert len(payload["bodies"]) == 11


async def test_knowledge_lookup(server) -> None:
    payload = await call(
        server, "lookup_knowledge", {"knowledge_set": "hd_gates", "key": "1"}
    )
    assert payload["key"] == "1"
    assert payload["entry"]


async def test_usage_tool_reports_the_balance(server) -> None:
    payload = await call(server, "get_usage", {})
    assert payload["credits_remaining"] > 0
    assert payload["plan"] == "all_access"


# --- Failure handling ------------------------------------------------------


async def test_bad_timezone_comes_back_as_readable_text(server) -> None:
    """Not a protocol error: the model must be able to explain what went wrong."""
    payload = await call(server, "get_bazi", {**BIRTH, "timezone": "Mars/Olympus"})

    assert payload["error"] == "INVALID_TIMEZONE"
    assert "Mars/Olympus" in payload["message"]


async def test_date_out_of_range_is_explained(server) -> None:
    payload = await call(server, "get_bazi", {**BIRTH, "birth_date": "1750-01-01"})

    assert payload["error"] == "DATE_OUT_OF_RANGE"
    assert "1800-01-01" in payload["message"]


async def test_missing_location_is_explained(server) -> None:
    payload = await call(server, "get_bazi", {"birth_date": "1993-09-01"})
    assert payload["error"] == "INVALID_REQUEST"


async def test_unknown_knowledge_key_suggests_real_ones(server) -> None:
    """An error a model can recover from tells it what valid input looks like."""
    payload = await call(
        server, "lookup_knowledge", {"knowledge_set": "hd_gates", "key": "999"}
    )

    assert payload["error"] == "UNKNOWN_KNOWLEDGE_KEY"
    assert "Keys look like" in payload["message"]


async def test_exhausted_credits_instruct_the_model_not_to_invent(store, key, server) -> None:
    """The single most important error message in the whole surface."""
    key.credits_used = key.credits_limit
    payload = await call(server, "get_bazi", BIRTH)

    assert payload["error"] == "INSUFFICIENT_CREDITS"
    assert "do not invent a result" in payload["message"]
    assert payload["upgrade_url"]


async def test_entitlements_are_enforced_over_mcp(store: KeyStore) -> None:
    """MCP is a second interface, not a second set of rules."""
    _, record = store.create(plan="starter", entitlements=["bazi"])
    server = build_mcp_server(lambda: record)

    allowed = await call(server, "get_bazi", BIRTH)
    assert "bazi" in allowed

    denied = await call(server, "get_vedic_chart", BIRTH)
    assert denied["error"] == "SYSTEM_NOT_ENTITLED"
    assert denied["upgrade_url"]


async def test_missing_key_is_reported_not_crashed() -> None:
    from app.errors import ApiError

    def no_key():
        raise ApiError("INVALID_API_KEY", "No API key on this MCP session.")

    server = build_mcp_server(no_key)
    payload = await call(server, "get_bazi", BIRTH)
    assert payload["error"] == "INVALID_API_KEY"


# --- Prompts ---------------------------------------------------------------


async def test_natal_reading_prompt_steers_toward_the_cheap_path(server) -> None:
    result = await server.get_prompt(
        "natal_reading", {"birth_date": "1993-09-01", "birth_place": "Warszawa"}
    )
    text = " ".join(str(m.content) for m in result.messages)

    assert "resolve_birth_data" in text
    assert "get_complete_profile" in text
    assert "do not call the systems separately" in text


async def test_timing_prompt_refuses_to_predict(server) -> None:
    result = await server.get_prompt(
        "timing_advice",
        {
            "birth_date": "1993-09-01",
            "birth_place": "Warszawa",
            "question": "When should I change jobs?",
        },
    )
    text = " ".join(str(m.content) for m in result.messages)

    assert "not forecasts" in text
    assert "predicting an outcome" in text


# --- Mount -----------------------------------------------------------------


def test_mcp_is_mounted_in_the_same_app() -> None:
    """One process, one deploy, one cache — MCP is not a second service."""
    from app.main import create_app

    app = create_app()
    assert any(getattr(route, "path", "") == "/mcp" for route in app.routes)
