"""Geocoding paths, with the network stubbed out.

These exist because the original suite skipped geocoding to avoid hitting
Nominatim from CI — and that gap hid a real bug: every call passed
`birth_date`/`birth_time` to a function whose parameters are `local_date` and
`local_time`, so `birth_place` resolution failed everywhere with a TypeError
dressed up as a calculation error. Found by driving the MCP server live.

The lesson encoded here: stub the transport, not the call. A test that skips the
call entirely proves nothing about whether we are calling it correctly.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from eldermind_core.services.geocoder import (
    LocationResolutionError,
    ResolvedLocation,
)

from tests.conftest import REFERENCE_DATE

WARSAW = ResolvedLocation(
    latitude=52.2297,
    longitude=21.0122,
    timezone="Europe/Warsaw",
    utc_datetime=datetime(2000, 1, 1, 11, 0, tzinfo=timezone.utc),
)


@pytest.fixture
def stub_geocoder(monkeypatch):
    """Replace only the network lookup; the real call signature still applies."""
    calls: list[dict] = []

    def fake(birth_place: str, local_date, local_time) -> ResolvedLocation:
        calls.append(
            {"place": birth_place, "date": local_date, "time": local_time}
        )
        if "nowhere" in birth_place.lower():
            raise LocationResolutionError(f"Nie znaleziono miejsca: {birth_place!r}.")
        return WARSAW

    for module in ("app.service", "app.routers.tools", "app.mcp_server"):
        monkeypatch.setattr(
            f"{module}.resolve_location_and_time", fake, raising=False
        )
    # The MCP tool imports it inside the function body, so patch the source too.
    monkeypatch.setattr(
        "eldermind_core.services.geocoder.resolve_location_and_time", fake
    )
    return calls


def test_geocode_endpoint(client: TestClient, stub_geocoder) -> None:
    response = client.post("/v1/utils/geocode", json={"place": "Warszawa, Polska"})

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["latitude"] == 52.2297
    assert payload["timezone"] == "Europe/Warsaw"


def test_geocode_failure_is_typed(client: TestClient, stub_geocoder) -> None:
    response = client.post("/v1/utils/geocode", json={"place": "Nowhere at all"})

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "GEOCODING_FAILED"


def test_birth_place_replaces_coordinates(client: TestClient, stub_geocoder) -> None:
    """A subject given only a place name must still produce a chart."""
    response = client.post(
        "/v1/bazi/chart",
        json={
            "subject": {
                "birth_date": "1993-09-01",
                "birth_time": "14:30",
                "birth_place": "Warszawa, Polska",
                "gender": "male",
                "reference_date": REFERENCE_DATE,
            }
        },
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["bazi"]
    location = payload["subject"]["resolved_location"]
    assert location["latitude"] == 52.2297
    assert location["resolved_from"] == "Warszawa, Polska"


def test_geocoder_is_called_with_the_subjects_own_date(
    client: TestClient, stub_geocoder
) -> None:
    """Timezone offsets are historical — resolving against the wrong date shifts them."""
    client.post(
        "/v1/bazi/chart",
        json={
            "subject": {
                "birth_date": "1993-09-01",
                "birth_time": "14:30",
                "birth_place": "Warszawa, Polska",
            }
        },
    )

    assert stub_geocoder, "geocoder was never called"
    assert stub_geocoder[0]["date"].isoformat() == "1993-09-01"
    assert stub_geocoder[0]["time"].isoformat() == "14:30:00"


def test_coordinates_take_priority_over_a_place_name(
    client: TestClient, stub_geocoder
) -> None:
    """Explicit coordinates must not trigger a pointless network round trip."""
    client.post(
        "/v1/bazi/chart",
        json={
            "subject": {
                "birth_date": "1993-09-01",
                "birth_time": "14:30",
                "latitude": 50.0647,
                "longitude": 19.945,
                "timezone": "Europe/Warsaw",
                "birth_place": "Warszawa, Polska",
            }
        },
    )
    assert not stub_geocoder, "geocoder was called despite explicit coordinates"


async def test_mcp_resolve_birth_data_tool(stub_geocoder, store) -> None:
    pytest.importorskip("mcp")
    import json

    from app.mcp_server import build_mcp_server

    key = next(iter(store._by_lookup.values()))
    server = build_mcp_server(lambda: key)

    result = await server.call_tool("resolve_birth_data", {"place": "Warszawa, Polska"})
    payload = json.loads(result.content[0].text)

    assert payload["latitude"] == 52.2297
    assert payload["timezone"] == "Europe/Warsaw"
