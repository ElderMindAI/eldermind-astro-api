"""Tests for the operator console endpoints (§6.5).

What separates these from the customer routes in `test_admin_api.py` is that
they deliberately are *not* scoped to an account — the operator's job is to see
every key and every call. So the properties worth defending are different:

1. **Numbers are honest or absent.** A ratio over zero events is `None`, not
   `0.0`; a machine we cannot read reports why rather than reporting zeros;
   revenue with no payments wired up is `None` rather than "0,00 zl".
2. **The filters mean what their names promise.** A key minted yesterday is not
   idle, and one failure out of three calls is not a 33% error rate worth
   showing anyone.
3. **Edits are recorded and survive.** A plan change is rare, consequential and
   must not be lost to a restart.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.auth import PLANS, UsageEvent, get_store
from app.config import get_settings
from app.main import create_app

# Both moved to conftest.py when the commerce tests started driving /admin/*
# too; re-exported here so the many references below read unchanged.
from tests.conftest import ADMIN, ADMIN_KEY  # noqa: E402,F401


def event(
    key_id: str,
    *,
    channel: str = "rest",
    credits: int = 1,
    status: int = 200,
    duration: int = 10,
    cached: bool = False,
    system: str | None = "bazi",
    endpoint: str = "/v1/bazi/chart",
    request_id: str = "req_test",
) -> UsageEvent:
    return UsageEvent(
        api_key_id=key_id,
        endpoint=endpoint,
        system=system,
        credits=credits,
        cached=cached,
        duration_ms=duration,
        status_code=status,
        request_id=request_id,
        channel=channel,
    )


# --- Statistics ------------------------------------------------------------


def test_stats_over_no_traffic_says_nothing_rather_than_zero(
    admin_client: TestClient,
) -> None:
    """A cache hit rate of 0% and 'no data' look identical on a tile and mean
    opposite things."""
    tiles = admin_client.get(
        "/admin/console/stats", headers=ADMIN
    ).json()["tiles"]

    assert tiles["requests"] == 0
    assert tiles["cache_hit_rate"] is None
    assert tiles["mcp_share"] is None
    assert tiles["p95"] is None
    # Payments arrive in phase 9; until then this is unknown, not zero.
    assert tiles["revenue_mtd"] is None


def test_mcp_share_reflects_real_traffic(admin_client: TestClient) -> None:
    """The number §6.5 calls the one that steers distribution decisions."""
    store = get_store()
    _, record = store.create(name="k", user_id="user-a")
    for _ in range(3):
        store.record_usage(event(record.key_id, channel="mcp"))
    store.record_usage(event(record.key_id, channel="rest"))

    tiles = admin_client.get("/admin/console/stats", headers=ADMIN).json()["tiles"]

    assert tiles["requests"] == 4
    assert tiles["mcp_share"] == 0.75


def test_stats_split_traffic_by_channel(admin_client: TestClient) -> None:
    store = get_store()
    _, record = store.create(name="k")
    store.record_usage(event(record.key_id, channel="mcp"))
    store.record_usage(event(record.key_id, channel="rest"))

    body = admin_client.get(
        "/admin/console/stats", params={"window": "24h"}, headers=ADMIN
    ).json()

    assert len(body["traffic"]) == 1
    assert body["traffic"][0]["mcp"] == 1
    assert body["traffic"][0]["rest"] == 1


def test_percentiles_and_error_rate_are_computed(admin_client: TestClient) -> None:
    store = get_store()
    _, record = store.create(name="k")
    for duration in (5, 10, 15, 20, 2000):
        store.record_usage(event(record.key_id, duration=duration))
    store.record_usage(event(record.key_id, status=500, duration=30))

    tiles = admin_client.get("/admin/console/stats", headers=ADMIN).json()["tiles"]

    assert tiles["p50"] == 15
    assert tiles["p99"] == 2000
    assert tiles["error_rate"] == round(1 / 6, 4)


def test_bundle_calls_are_counted_not_dropped(admin_client: TestClient) -> None:
    """A bundle names no single system. It is also the most valuable call we
    serve, so it gets its own row rather than vanishing from the ranking."""
    store = get_store()
    _, record = store.create(name="k")
    store.record_usage(event(record.key_id, system=None, credits=6))

    systems = admin_client.get(
        "/admin/console/stats", headers=ADMIN
    ).json()["systems"]

    assert systems[0]["system"] == "bundle"
    assert systems[0]["credits"] == 6


def test_response_codes_separate_throttling_from_client_error(
    admin_client: TestClient,
) -> None:
    store = get_store()
    _, record = store.create(name="k")
    store.record_usage(event(record.key_id, status=429))
    store.record_usage(event(record.key_id, status=422))

    groups = {
        row["group"]: row["count"]
        for row in admin_client.get(
            "/admin/console/stats", headers=ADMIN
        ).json()["statuses"]
    }

    assert groups["429"] == 1
    assert groups["4xx"] == 1


# --- Events ----------------------------------------------------------------


def test_events_can_be_filtered_to_billable_or_free(admin_client: TestClient) -> None:
    """Free calls are recorded so the traffic share is honest; this filter is
    what keeps them out of the way when the question is about money."""
    store = get_store()
    _, record = store.create(name="k")
    store.record_usage(event(record.key_id, credits=1))
    store.record_usage(
        event(record.key_id, credits=0, endpoint="/v1/utils/geocode", system=None)
    )

    paid = admin_client.get(
        "/admin/console/events", params={"billable": "paid"}, headers=ADMIN
    ).json()["events"]
    free = admin_client.get(
        "/admin/console/events", params={"billable": "free"}, headers=ADMIN
    ).json()["events"]

    assert [e["endpoint"] for e in paid] == ["/v1/bazi/chart"]
    assert [e["endpoint"] for e in free] == ["/v1/utils/geocode"]


def test_events_can_be_found_by_request_id(admin_client: TestClient) -> None:
    """The filter that turns 'something broke yesterday' into a row."""
    store = get_store()
    _, record = store.create(name="k")
    store.record_usage(event(record.key_id, request_id="req_wanted"))
    store.record_usage(event(record.key_id, request_id="req_other"))

    found = admin_client.get(
        "/admin/console/events", params={"request_id": "req_wanted"}, headers=ADMIN
    ).json()["events"]

    assert [e["request_id"] for e in found] == ["req_wanted"]


def test_events_carry_the_key_prefix_not_just_an_id(admin_client: TestClient) -> None:
    store = get_store()
    _, record = store.create(name="k")
    store.record_usage(event(record.key_id))

    row = admin_client.get("/admin/console/events", headers=ADMIN).json()["events"][0]

    assert row["key_prefix"] == record.key_prefix


def test_events_can_be_filtered_by_channel(admin_client: TestClient) -> None:
    store = get_store()
    _, record = store.create(name="k")
    store.record_usage(event(record.key_id, channel="mcp"))
    store.record_usage(event(record.key_id, channel="rest"))

    rows = admin_client.get(
        "/admin/console/events", params={"channel": "mcp"}, headers=ADMIN
    ).json()["events"]

    assert [r["channel"] for r in rows] == ["mcp"]


# --- Key filters -----------------------------------------------------------


def test_near_limit_lists_the_upsell_candidates(admin_client: TestClient) -> None:
    store = get_store()
    _, hungry = store.create(name="hungry")
    _, quiet = store.create(name="quiet")
    hungry.credits_used = int(hungry.credits_limit * 0.9)

    names = [
        k["name"]
        for k in admin_client.get(
            "/admin/console/keys", params={"filter": "near_limit"}, headers=ADMIN
        ).json()["keys"]
    ]

    assert "hungry" in names
    assert "quiet" not in names


def test_a_revoked_key_is_never_an_upsell_candidate(admin_client: TestClient) -> None:
    store = get_store()
    _, record = store.create(name="gone")
    record.credits_used = record.credits_limit
    store.revoke_by_id(record.key_id)

    names = [
        k["name"]
        for k in admin_client.get(
            "/admin/console/keys", params={"filter": "near_limit"}, headers=ADMIN
        ).json()["keys"]
    ]

    assert "gone" not in names


def test_a_fresh_key_is_new_not_idle(admin_client: TestClient) -> None:
    """'Zero calls for 14 days' has to mean a customer going quiet, not one who
    signed up this morning — otherwise the win-back list is all new signups."""
    store = get_store()
    store.create(name="minted-today")

    names = [
        k["name"]
        for k in admin_client.get(
            "/admin/console/keys", params={"filter": "idle"}, headers=ADMIN
        ).json()["keys"]
    ]

    assert names == []


def test_an_old_unused_key_is_idle(admin_client: TestClient) -> None:
    store = get_store()
    _, record = store.create(name="forgotten")
    record.created_at = datetime.now(timezone.utc) - timedelta(days=40)

    names = [
        k["name"]
        for k in admin_client.get(
            "/admin/console/keys", params={"filter": "idle"}, headers=ADMIN
        ).json()["keys"]
    ]

    assert names == ["forgotten"]


def test_error_filter_ignores_keys_with_too_few_calls(
    admin_client: TestClient,
) -> None:
    """One failure out of three is 33% and says nothing about the client."""
    store = get_store()
    _, record = store.create(name="barely-used")
    store.record_usage(event(record.key_id, status=500))
    store.record_usage(event(record.key_id))

    rows = admin_client.get(
        "/admin/console/keys", params={"filter": "errors"}, headers=ADMIN
    ).json()["keys"]

    assert rows == []


def test_error_filter_finds_a_client_we_are_breaking(admin_client: TestClient) -> None:
    store = get_store()
    _, record = store.create(name="broken")
    for _ in range(50):
        store.record_usage(event(record.key_id))
    store.record_usage(event(record.key_id, status=500))

    rows = admin_client.get(
        "/admin/console/keys", params={"filter": "errors"}, headers=ADMIN
    ).json()["keys"]

    assert [r["name"] for r in rows] == ["broken"]
    assert rows[0]["errors_5xx"] == 1


# --- Editing a key ---------------------------------------------------------


def test_an_edit_without_a_reason_is_refused(admin_client: TestClient) -> None:
    """The reason is the only audit trail there is until phase 9."""
    _, record = get_store().create(name="k")

    response = admin_client.patch(
        f"/admin/console/keys/{record.key_id}",
        json={"reason": "   ", "plan": "business"},
        headers=ADMIN,
    )

    assert response.status_code == 400
    assert response.json()["error"]["field"] == "reason"


def test_changing_the_plan_brings_its_numbers_with_it(
    admin_client: TestClient,
) -> None:
    """Otherwise the word 'business' sits on top of free-tier quotas."""
    _, record = get_store().create(name="k", plan="free")

    body = admin_client.patch(
        f"/admin/console/keys/{record.key_id}",
        json={"reason": "kupil plan", "plan": "business"},
        headers=ADMIN,
    ).json()

    assert body["key"]["plan"] == "business"
    assert body["key"]["credits_limit"] == 150_000
    assert body["key"]["rate_limit_rpm"] == 1_200


def test_granting_credits_raises_the_limit_and_keeps_the_history(
    admin_client: TestClient,
) -> None:
    """What a customer consumed is a fact; editing it away would destroy the
    only record of it."""
    # Derived from PLANS, not written out: the free allowance is a price-list
    # decision that has already changed once, and what this test is actually
    # about is that a grant adds to the limit while leaving `credits_used`
    # alone. Hard-coding the allowance made it fail for the wrong reason.
    free_allowance = PLANS["free"]["credits"]
    _, record = get_store().create(name="k", plan="free")
    record.credits_used = free_allowance  # the whole allowance already spent

    body = admin_client.patch(
        f"/admin/console/keys/{record.key_id}",
        json={"reason": "przeprosiny za awarie", "credits_grant": 500},
        headers=ADMIN,
    ).json()

    assert body["key"]["credits_limit"] == free_allowance + 500
    assert body["key"]["credits_used"] == free_allowance
    assert body["key"]["credits_remaining"] == 500


def test_credits_cannot_be_taken_back(admin_client: TestClient) -> None:
    _, record = get_store().create(name="k")

    response = admin_client.patch(
        f"/admin/console/keys/{record.key_id}",
        json={"reason": "pomylka", "credits_grant": -100},
        headers=ADMIN,
    )

    assert response.status_code == 400


def test_the_operator_can_revoke_a_key_with_no_account(
    admin_client: TestClient,
) -> None:
    """The demo key belongs to nobody, so there is no account to check it
    against — and the customer route rightly refuses to revoke it."""
    _, record = get_store().create(name="demo")
    assert record.user_id is None

    response = admin_client.post(
        f"/admin/console/keys/{record.key_id}/revoke", headers=ADMIN
    )

    assert response.status_code == 200
    assert record.revoked_at is not None


def test_key_detail_shows_the_system_breakdown(admin_client: TestClient) -> None:
    store = get_store()
    _, record = store.create(name="k")
    store.record_usage(event(record.key_id, system="bazi"))
    store.record_usage(event(record.key_id, system="bazi"))
    store.record_usage(event(record.key_id, system="vedic"))

    body = admin_client.get(
        f"/admin/console/keys/{record.key_id}", headers=ADMIN
    ).json()

    assert body["systems"][0] == {"system": "bazi", "requests": 2}
    assert body["totals"]["requests"] == 3


def test_key_detail_for_an_unknown_key_is_a_404(admin_client: TestClient) -> None:
    assert (
        admin_client.get("/admin/console/keys/nope", headers=ADMIN).status_code == 404
    )


# --- Health ----------------------------------------------------------------


def test_health_states_what_it_cannot_measure(admin_client: TestClient) -> None:
    """Development happens on Windows and the VPS does not exist yet. A page
    showing `load 0.00` there would be worse than one showing nothing, because
    zero looks like an answer."""
    body = admin_client.get("/admin/console/health", headers=ADMIN).json()

    assert body["engine_version"]
    assert body["process"]["uptime_seconds"] >= 0
    if not body["system"]["available"]:
        assert body["system"]["reason"]

    # The transit queue exists since phase 10, but there is no Redis here.
    # What must hold is the rule, not the wording: an unreadable queue reports
    # `None`, never `0`. On a dashboard "no jobs waiting" and "nobody is
    # draining this queue" look identical and mean opposite things.
    queue = body["queue"]
    assert queue["available"] is False
    assert queue["depth"] is None, "unmeasurable depth reported as a number"
    assert queue["workers"] is None
    assert queue["reason"], "refused to measure without saying why"


def test_health_carries_the_migration_thresholds(admin_client: TestClient) -> None:
    """§2.5's thresholds travel with the numbers so the page draws its warning
    lines from one definition rather than a second copy."""
    thresholds = admin_client.get(
        "/admin/console/health", headers=ADMIN
    ).json()["thresholds"]

    # Per core: the load limits scale with the machine that reports them.
    assert thresholds["load_5"]["critical"] == round(1.5 * (os.cpu_count() or 1), 1)
    assert thresholds["ram_available_mb"]["critical"] == 300


# --- OAuth clients ---------------------------------------------------------


def test_clients_listing_is_empty_not_broken(admin_client: TestClient) -> None:
    assert admin_client.get("/admin/console/clients", headers=ADMIN).json() == {
        "clients": []
    }


def test_blocking_an_unknown_client_is_a_404(admin_client: TestClient) -> None:
    response = admin_client.post(
        "/admin/console/clients/nobody/block", headers=ADMIN
    )
    assert response.status_code == 404
