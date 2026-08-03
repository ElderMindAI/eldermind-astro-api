"""Every charged call leaves an event, whichever channel it arrived on.

Phase 7 shipped a console that reads `usage_events` and a `channel` column to
split REST from MCP — and nothing on the MCP side ever wrote a row. The tools
called `charge()` and stopped there, so "share of traffic over MCP", which §6.5
names as the number deciding whether to invest in MCP directories or in SEO,
read zero however busy the connector was. The REST side had a quieter version of
the same hole: `/v1/ephemeris/positions` charged a credit and recorded nothing.

The property worth defending is not "MCP writes events" but the one that would
have caught both: **credits charged and credits recorded must agree.** These
tests compare the two totals rather than counting rows, so a future endpoint
that charges without metering fails here rather than being discovered months
later as a chart that disagrees with the invoice.
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app.auth import KeyStore, get_store

from tests.conftest import REFERENCE_DATE, SUBJECT

pytest.importorskip("mcp", reason="MCP SDK not installed")

from app.mcp_server import build_mcp_server  # noqa: E402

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
    return build_mcp_server(lambda: key, lambda: "req_fixed_for_the_test")


async def call(server, name: str, arguments: dict) -> dict:
    result = await server.call_tool(name, arguments)
    return json.loads(result.content[0].text)


def events(store: KeyStore, key_id: str) -> list:
    return [e for e in store.usage_events if e.api_key_id == key_id]


# --- MCP -------------------------------------------------------------------


async def test_mcp_tool_call_is_recorded_as_mcp_traffic(store, key, server) -> None:
    """The gap phase 7 left behind, stated as one assertion."""
    await call(server, "get_human_design", BIRTH)

    recorded = events(store, key.key_id)
    assert len(recorded) == 1
    assert recorded[0].channel == "mcp"
    assert recorded[0].endpoint == "mcp:get_human_design"
    assert recorded[0].system == "human_design"
    assert recorded[0].credits == 1


async def test_mcp_event_carries_a_request_id(store, key, server) -> None:
    """The console lets you paste a `request_id` from a support ticket. An event
    without one is a row nobody can find again."""
    await call(server, "get_bazi", BIRTH)

    assert events(store, key.key_id)[0].request_id == "req_fixed_for_the_test"


async def test_bundle_is_one_event_at_the_discounted_rate(store, key, server) -> None:
    await call(server, "get_complete_profile", BIRTH)

    recorded = events(store, key.key_id)
    assert len(recorded) == 1
    assert recorded[0].credits == 6
    # No single system owns a bundle row — the same rule the REST bundle follows.
    assert recorded[0].system is None


async def test_free_mcp_tools_are_recorded_at_zero_credits(store, key, server) -> None:
    """`resolve_birth_data` opens nearly every MCP session. Leaving it out would
    understate exactly the traffic share the number exists to measure."""
    import eldermind_core.services.geocoder as geocoder

    from dataclasses import dataclass

    @dataclass
    class _Resolved:
        latitude: float
        longitude: float
        timezone: str

    original = geocoder.resolve_location_and_time
    geocoder.resolve_location_and_time = lambda **kwargs: _Resolved(
        52.23, 21.01, "Europe/Warsaw"
    )
    try:
        await call(server, "resolve_birth_data", {"place": "Warszawa, Polska"})
    finally:
        geocoder.resolve_location_and_time = original

    recorded = events(store, key.key_id)
    assert len(recorded) == 1
    assert recorded[0].credits == 0
    assert recorded[0].channel == "mcp"


async def test_account_status_reads_are_not_recorded(store, key, server) -> None:
    """`get_usage` answers a question about the account rather than doing work
    for it; recording it would make checking the call list extend the call list."""
    await call(server, "get_usage", {})

    assert events(store, key.key_id) == []


async def test_a_refused_call_costs_nothing_and_records_nothing(
    store, key, server
) -> None:
    key.credits_used = key.credits_limit
    payload = await call(server, "get_bazi", BIRTH)

    assert payload["error"] == "INSUFFICIENT_CREDITS"
    assert events(store, key.key_id) == []


async def test_a_failed_calculation_records_nothing(store, key, server) -> None:
    payload = await call(server, "get_bazi", {**BIRTH, "timezone": "Mars/Olympus"})

    assert payload["error"] == "INVALID_TIMEZONE"
    assert events(store, key.key_id) == []


# --- REST ------------------------------------------------------------------


def test_ephemeris_positions_records_the_credit_it_charges(
    client: TestClient, store
) -> None:
    response = client.post(
        "/v1/ephemeris/positions", json={"datetime_utc": "2026-07-31T14:30:00Z"}
    )
    assert response.status_code == 200

    key_id = next(iter(store._by_lookup.values())).key_id
    recorded = events(store, key_id)
    assert [e.endpoint for e in recorded] == ["/v1/ephemeris/positions"]
    assert recorded[0].channel == "rest"
    assert recorded[0].credits == 1


def test_knowledge_charges_the_credit_it_advertises(
    client: TestClient, store
) -> None:
    """§3.2 and the OpenAPI summary both say one credit; before phase 8 the
    route took none, so the same material cost different amounts depending on
    whether you asked over REST or over MCP."""
    before = next(iter(store._by_lookup.values())).credits_used

    assert client.get("/v1/knowledge/hd_gates/1").status_code == 200

    record = next(iter(store._by_lookup.values()))
    assert record.credits_used == before + 1
    assert events(store, record.key_id)[0].endpoint == "/v1/knowledge/hd_gates"


def test_an_unknown_knowledge_key_is_free(client: TestClient, store) -> None:
    before = next(iter(store._by_lookup.values())).credits_used

    assert client.get("/v1/knowledge/hd_gates/999").status_code == 404

    assert next(iter(store._by_lookup.values())).credits_used == before


# --- The property that would have caught both ------------------------------


def test_credits_charged_equal_credits_recorded(client: TestClient, store) -> None:
    """One number against the other, across a mixed session."""
    client.post("/v1/human-design/chart", json={"subject": SUBJECT})
    client.post("/v1/ephemeris/positions", json={"datetime_utc": "2026-07-31T14:30:00Z"})
    client.get("/v1/knowledge/hd_gates/1")
    client.post(
        "/v1/profile/complete",
        json={"subject": SUBJECT, "systems": ["bazi", "numerology"]},
    )

    record = next(iter(store._by_lookup.values()))
    recorded = sum(e.credits for e in events(store, record.key_id))
    assert recorded == record.credits_used
    assert record.credits_used == 1 + 1 + 1 + 2


async def test_charged_equals_recorded_over_mcp_too(store, key, server) -> None:
    await call(server, "get_human_design", BIRTH)
    await call(server, "get_complete_profile", BIRTH)
    await call(
        server, "lookup_knowledge", {"knowledge_set": "hd_gates", "key": "1"}
    )
    await call(
        server, "get_planetary_positions", {"datetime_utc": "2026-07-31T14:30:00Z"}
    )

    recorded = sum(e.credits for e in events(store, key.key_id))
    assert recorded == key.credits_used
    assert key.credits_used == 1 + 6 + 1 + 1
