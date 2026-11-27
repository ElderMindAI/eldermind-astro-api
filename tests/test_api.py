"""End-to-end tests for the REST surface.

These assert the contract a paying client builds against: the shape of a
success, the shape of a failure, and the promises the plan makes about
determinism, partial success and payload size.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from eldermind_core.profile import ALL_SYSTEMS

from tests.conftest import REFERENCE_DATE, SUBJECT

SYSTEM_ROUTES = {
    "western": "/v1/western/natal",
    "vedic": "/v1/vedic/chart",
    "human_design": "/v1/human-design/chart",
    "gene_keys": "/v1/gene-keys/profile",
    "matrix": "/v1/matrix/destiny",
    "bazi": "/v1/bazi/chart",
    "numerology": "/v1/numerology/profile",
    "draconic": "/v1/draconic/chart",
}


def test_every_system_has_its_own_endpoint() -> None:
    """Bloker B3: usage must be meterable per system, so each gets a route."""
    assert set(SYSTEM_ROUTES) == set(ALL_SYSTEMS)


@pytest.mark.parametrize("system,route", sorted(SYSTEM_ROUTES.items()))
def test_single_system_endpoint(client: TestClient, system: str, route: str) -> None:
    response = client.post(route, json={"subject": SUBJECT, "detail": "standard"})

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload[system], f"{system} returned an empty payload"
    assert payload["meta"]["errors"] == []
    assert payload["meta"]["reference_date"] == REFERENCE_DATE
    # Only the requested system comes back — the client pays for one, sees one.
    assert set(payload) == {"meta", "subject", system}


def test_matrix_endpoint_carries_engine_1_1_fields(client: TestClient) -> None:
    """REST default (`standard`): octagram and love-money line, no 64-point ring."""
    response = client.post("/v1/matrix/destiny", json={"subject": SUBJECT})
    assert response.status_code == 200, response.text
    matrix = response.json()["matrix"]

    assert matrix["octagram"]["left"] == {"value": 1, "name": "Mag", "in1": 12, "in2": 11}
    assert matrix["love_money"] == {"love": 8, "mid": 20, "money": 7}
    assert matrix["timeline"]["decades"]["30"]["vertex"] == "top_right"
    assert "lines.relationship" in matrix["deprecated"]
    assert "age_ring" not in matrix

    full = client.post("/v1/matrix/destiny", json={"subject": SUBJECT, "detail": "full"})
    assert len(full.json()["matrix"]["age_ring"]) == 64


def test_health(client: TestClient) -> None:
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_every_response_carries_tracing_headers(client: TestClient) -> None:
    """A client reporting a problem has nothing to quote without these."""
    response = client.get("/health")
    assert response.headers["X-Request-Id"].startswith("req_")
    assert response.headers["X-Engine-Version"]
    assert float(response.headers["X-Response-Time-Ms"]) >= 0


def test_complete_profile_returns_all_eight(client: TestClient) -> None:
    response = client.post("/v1/profile/complete", json={"subject": SUBJECT})

    assert response.status_code == 200, response.text
    payload = response.json()
    for system in ALL_SYSTEMS:
        assert system in payload, f"missing {system}"
    assert payload["meta"]["credits_charged"] == 6, "bundle discount not applied"
    assert payload["meta"]["errors"] == []


def test_bundle_is_cheaper_than_calling_systems_separately(client: TestClient) -> None:
    """The discount is what steers clients into one call instead of eight."""
    response = client.post("/v1/profile/complete", json={"subject": SUBJECT})
    bundle = response.json()["meta"]["credits_charged"]
    separately = 1 + 2 + 1 + 1 + 1 + 1 + 1 + 1
    assert bundle < separately


def test_system_selection_is_honoured(client: TestClient) -> None:
    response = client.post(
        "/v1/profile/complete",
        json={"subject": SUBJECT, "systems": ["bazi", "numerology"]},
    )

    payload = response.json()
    assert "bazi" in payload and "numerology" in payload
    assert "vedic" not in payload
    assert payload["meta"]["credits_charged"] == 2


def test_detail_levels_change_payload_size(client: TestClient) -> None:
    sizes = {}
    for detail in ("summary", "standard", "full"):
        response = client.post(
            "/v1/profile/complete", json={"subject": SUBJECT, "detail": detail}
        )
        assert response.status_code == 200
        sizes[detail] = len(response.content)

    assert sizes["summary"] < sizes["standard"] < sizes["full"]
    # Bloker B6: the summary must be small enough to hand a model without
    # swallowing its context window.
    assert sizes["summary"] < sizes["full"] / 5


def test_pinned_reference_date_is_reproducible(client: TestClient) -> None:
    """The promise that makes caching correct and an SLA possible (B1).

    Compares the chart data only. Wall-clock timing, the cache flag and the
    credit balance are per-request facts about the call, not about the subject —
    they are *expected* to differ, and folding them in would make this test
    assert something false.
    """
    first = client.post("/v1/profile/complete", json={"subject": SUBJECT}).json()
    second = client.post("/v1/profile/complete", json={"subject": SUBJECT}).json()

    def chart_only(payload: dict) -> dict:
        return {key: value for key, value in payload.items() if key != "meta"}

    assert chart_only(first) == chart_only(second)
    assert first["meta"]["reference_date"] == second["meta"]["reference_date"]
    assert first["meta"]["engine_version"] == second["meta"]["engine_version"]


def test_second_identical_request_is_served_from_cache(client: TestClient) -> None:
    body = {"subject": SUBJECT, "detail": "standard"}
    assert client.post("/v1/profile/complete", json=body).json()["meta"]["cached"] is False
    assert client.post("/v1/profile/complete", json=body).json()["meta"]["cached"] is True


def test_cache_serves_every_detail_level_from_one_computation(client: TestClient) -> None:
    """One computed profile, three projections — that is what lifts the hit rate."""
    client.post("/v1/profile/complete", json={"subject": SUBJECT, "detail": "full"})
    response = client.post(
        "/v1/profile/complete", json={"subject": SUBJECT, "detail": "summary"}
    )
    assert response.json()["meta"]["cached"] is True


def test_name_is_optional(client: TestClient) -> None:
    """Bloker B2: no name means no personal identifier is processed at all."""
    subject = {key: value for key, value in SUBJECT.items() if key != "full_name"}
    response = client.post("/v1/numerology/profile", json={"subject": subject})

    assert response.status_code == 200
    numerology = response.json()["numerology"]
    assert numerology["life_path"] is not None
    assert numerology["expression_number"] is None
    assert numerology["soul_urge_number"] is None


def test_unknown_birth_time_is_flagged_not_hidden(client: TestClient) -> None:
    subject = {key: value for key, value in SUBJECT.items() if key != "birth_time"}
    subject["birth_time_unknown"] = True
    response = client.post("/v1/western/natal", json={"subject": subject})

    assert response.status_code == 200
    payload = response.json()
    assert payload["subject"]["birth_time_assumed"] is True
    assert any("not supplied" in w for w in payload["meta"]["warnings"])


# --- Error contract (§3.6) -------------------------------------------------


def _assert_envelope(response, code: str, status: int) -> dict:
    assert response.status_code == status, response.text
    error = response.json()["error"]
    assert error["code"] == code
    assert error["request_id"].startswith("req_")
    assert error["docs_url"].endswith(code.lower().replace("_", "-"))
    return error


def test_invalid_timezone_is_typed(client: TestClient) -> None:
    subject = {**SUBJECT, "timezone": "Mars/Olympus"}
    response = client.post("/v1/western/natal", json={"subject": subject})
    error = _assert_envelope(response, "INVALID_TIMEZONE", 422)
    assert error["field"] == "timezone"


def test_date_out_of_range_is_typed(client: TestClient) -> None:
    """Bloker B7: a clear message instead of a cryptic ephemeris failure."""
    subject = {**SUBJECT, "birth_date": "1750-06-15"}
    response = client.post("/v1/western/natal", json={"subject": subject})
    error = _assert_envelope(response, "DATE_OUT_OF_RANGE", 422)
    assert "1800-01-01" in error["message"]


def test_daylight_saving_gap_is_rejected(client: TestClient) -> None:
    """02:30 on this date never existed in Warsaw; guessing would be worse."""
    subject = {**SUBJECT, "birth_date": "1993-03-28", "birth_time": "02:30"}
    response = client.post("/v1/western/natal", json={"subject": subject})
    _assert_envelope(response, "AMBIGUOUS_LOCAL_TIME", 422)


def test_polar_latitude_explains_itself(client: TestClient) -> None:
    """Placidus is undefined past the polar circle — say so, do not 500."""
    subject = {**SUBJECT, "latitude": 69.6492, "longitude": 18.9553, "timezone": "Europe/Oslo"}
    response = client.post("/v1/western/natal", json={"subject": subject})

    assert response.status_code == 200
    errors = response.json()["meta"]["errors"]
    assert errors and errors[0]["code"] == "HOUSE_SYSTEM_UNAVAILABLE"
    assert "whole_sign" in errors[0]["message"]


def test_polar_birth_still_gets_its_vedic_chart(client: TestClient) -> None:
    """Partial success in practice: one broken system, seven delivered."""
    subject = {**SUBJECT, "latitude": 69.6492, "longitude": 18.9553, "timezone": "Europe/Oslo"}
    response = client.post("/v1/profile/complete", json={"subject": subject})

    payload = response.json()
    assert response.status_code == 200
    assert payload["vedic"]["ascendant"]["sign"]
    assert payload["human_design"]["mechanics"]["type"]


def test_missing_location_is_rejected(client: TestClient) -> None:
    response = client.post(
        "/v1/western/natal", json={"subject": {"birth_date": "1993-09-01"}}
    )
    _assert_envelope(response, "INVALID_REQUEST", 400)


def test_out_of_range_latitude_is_rejected(client: TestClient) -> None:
    subject = {**SUBJECT, "latitude": 91.0}
    response = client.post("/v1/western/natal", json={"subject": subject})
    _assert_envelope(response, "INVALID_REQUEST", 400)


def test_empty_system_selection_is_rejected(client: TestClient) -> None:
    response = client.post(
        "/v1/profile/complete", json={"subject": SUBJECT, "systems": []}
    )
    _assert_envelope(response, "INVALID_REQUEST", 400)


# --- Primitives ------------------------------------------------------------


def test_ephemeris_needs_no_birth_data(client: TestClient) -> None:
    """No personal data in, so this is the endpoint for the free tier (§9.3)."""
    response = client.post(
        "/v1/ephemeris/positions", json={"datetime_utc": "2026-07-31T14:30:00Z"}
    )

    assert response.status_code == 200
    payload = response.json()
    assert len(payload["bodies"]) == 11
    assert payload["julian_day_ut"] > 2_460_000
    assert "ascendant" not in payload, "no coordinates given, so no Ascendant"


def test_ephemeris_with_coordinates_adds_angles(client: TestClient) -> None:
    response = client.post(
        "/v1/ephemeris/positions",
        json={
            "datetime_utc": "2026-07-31T14:30:00Z",
            "latitude": 52.2297,
            "longitude": 21.0122,
        },
    )

    payload = response.json()
    assert payload["ascendant"]["name"] == "Ascendant"
    assert len(payload["houses"]) == 12


def test_ephemeris_body_filter(client: TestClient) -> None:
    response = client.post(
        "/v1/ephemeris/positions",
        json={"datetime_utc": "2026-07-31T14:30:00Z", "bodies": ["Sun", "Moon"]},
    )
    assert [b["name"] for b in response.json()["bodies"]] == ["Sun", "Moon"]


def test_ephemeris_rejects_unknown_bodies(client: TestClient) -> None:
    response = client.post(
        "/v1/ephemeris/positions",
        json={"datetime_utc": "2026-07-31T14:30:00Z", "bodies": ["Vulcan"]},
    )
    error = _assert_envelope(response, "INVALID_REQUEST", 400)
    assert "Vulcan" in error["message"]


def test_ephemeris_rejects_unparseable_datetime(client: TestClient) -> None:
    response = client.post("/v1/ephemeris/positions", json={"datetime_utc": "yesterday"})
    _assert_envelope(response, "INVALID_REQUEST", 400)


def test_sidereal_differs_from_tropical(client: TestClient) -> None:
    """The ayanamsa is ~24° in 2026; if these matched, the mode never applied."""
    body = {"datetime_utc": "2026-07-31T14:30:00Z", "bodies": ["Sun"]}
    tropical = client.post("/v1/ephemeris/positions", json=body).json()
    sidereal = client.post(
        "/v1/ephemeris/positions", json={**body, "zodiac": "sidereal"}
    ).json()

    difference = (
        tropical["bodies"][0]["longitude"] - sidereal["bodies"][0]["longitude"]
    ) % 360
    assert 20 < difference < 30


def test_knowledge_lookup(client: TestClient) -> None:
    response = client.get("/v1/knowledge/hd_gates")
    assert response.status_code == 200
    assert len(response.json()["entries"]) == 64


def test_unknown_knowledge_set_is_typed(client: TestClient) -> None:
    response = client.get("/v1/knowledge/tarot")
    _assert_envelope(response, "UNKNOWN_KNOWLEDGE_KEY", 404)


def test_system_catalogue_is_self_describing(client: TestClient) -> None:
    """What a client (or a model) reads first to find out what is on offer."""
    payload = client.get("/v1/meta/systems").json()

    assert {s["key"] for s in payload["systems"]} == set(ALL_SYSTEMS)
    assert all(s["credits"] >= 1 and s["description"] for s in payload["systems"])
    assert payload["detail_levels"] == ["summary", "standard", "full"]


def test_openapi_documents_every_endpoint(client: TestClient) -> None:
    schema = client.get("/openapi.json").json()
    for route in SYSTEM_ROUTES.values():
        assert route in schema["paths"], f"{route} missing from OpenAPI"
    assert "/v1/profile/complete" in schema["paths"]
    # No stray query parameters from the closure-registered handlers.
    western = schema["paths"]["/v1/western/natal"]["post"]
    assert "parameters" not in western or western["parameters"] == []
