"""Tests for the commercial layer: keys, entitlements, credits, rate limiting.

The properties worth guarding are the ones that cost real money or real trust if
they break: a key must never be stored in plaintext, a rejected request must
never be charged, and a customer on the wrong plan must be told which problem
they actually have.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.auth import (
    KeyStore,
    generate_key,
    hash_key,
    key_prefix,
    verify_key_hash,
)
from app.config import get_settings

from tests.conftest import ADMIN

from tests.conftest import AUTH, SUBJECT


# --- Key handling ----------------------------------------------------------


def test_plaintext_key_is_never_stored(store: KeyStore) -> None:
    """A database leak must not hand anyone a working key (§7.1)."""
    raw, record = store.create(name="leak test", plan="all_access")

    assert raw not in record.key_hash
    assert record.key_hash.startswith("hmac-sha256$")
    # The prefix is deliberately non-secret: it is what the dashboard shows.
    assert record.key_prefix == raw[:12]
    assert len(record.key_prefix) < len(raw)


def test_key_verification_round_trip(store: KeyStore) -> None:
    raw, record = store.create()
    assert store.verify(raw) is record
    assert store.verify(generate_key()) is None


def test_hash_depends_on_the_pepper(monkeypatch) -> None:
    """The pepper is the whole point: without it the database is enough.

    `key_lookup` is an unpeppered SHA-256 sitting in the same row, so anyone who
    can write to `api_keys` could pick both columns and mint themselves a key.
    They can only do that if `key_hash` is computable from the key alone.
    """
    raw = generate_key()

    get_settings.cache_clear()
    monkeypatch.setenv("ELDERMIND_KEY_PEPPER", "a" * 40)
    first = hash_key(raw)

    get_settings.cache_clear()
    monkeypatch.setenv("ELDERMIND_KEY_PEPPER", "b" * 40)
    second = hash_key(raw)

    assert first != second, "hash ignored the pepper — the database alone forges keys"
    assert not verify_key_hash(first, raw), "a hash from another pepper verified"
    assert verify_key_hash(second, raw)

    get_settings.cache_clear()


def test_keys_hashed_with_argon2id_still_verify() -> None:
    """Rows minted before the HMAC scheme can never be rewritten.

    The plaintext they were derived from was shown once and discarded, so the
    only way those keys keep working is if `verify` still reads the old format.
    Deleting this branch would silently kill every key issued before the change.
    """
    from argon2 import PasswordHasher

    raw = generate_key()
    legacy = PasswordHasher().hash(raw)

    assert legacy.startswith("$argon2id$")
    assert verify_key_hash(legacy, raw)
    assert not verify_key_hash(legacy, generate_key())


def test_production_refuses_to_start_without_a_pepper() -> None:
    """An empty pepper still produces valid-looking hashes.

    That is exactly why this has to fail at startup: the mistake is invisible
    at runtime and would only surface as "the database leaked and the keys
    turned out to be forgeable".
    """
    from app.config import Settings

    base = {
        "env": "production",
        "use_redis": True,
        "base_url": "https://api.eldermind.io",
        "supabase_url": "https://x.supabase.co",
        "supabase_service_role_key": "service-role",
    }

    with pytest.raises(RuntimeError, match="ELDERMIND_KEY_PEPPER"):
        Settings(**base, key_pepper="").validate_production()

    with pytest.raises(RuntimeError, match="ELDERMIND_KEY_PEPPER"):
        Settings(**base, key_pepper="too-short").validate_production()

    Settings(**base, key_pepper="x" * 32).validate_production()


def test_unrecognised_hash_format_is_refused_not_guessed() -> None:
    """A truncated or corrupt row must fail closed."""
    raw = generate_key()

    assert not verify_key_hash("", raw)
    assert not verify_key_hash(raw, raw)
    assert not verify_key_hash("sha256$deadbeef", raw)


def test_revoked_key_stops_working(store: KeyStore) -> None:
    raw, _ = store.create()
    assert store.verify(raw) is not None
    assert store.revoke(raw) is True
    assert store.verify(raw) is None


def test_key_prefix_identifies_without_revealing() -> None:
    raw = generate_key()
    assert key_prefix(raw) == raw[:12]
    assert raw.startswith("sk_live_")


# --- Authentication boundary ----------------------------------------------


def test_calculation_requires_a_key(anonymous_client: TestClient) -> None:
    response = anonymous_client.post("/v1/bazi/chart", json={"subject": SUBJECT})

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "INVALID_API_KEY"
    # Since phase 6 the challenge also points at the OAuth metadata (RFC 9728),
    # which is what lets a chat connector discover the flow rather than just
    # failing. See tests/test_oauth.py for the discovery path itself.
    assert response.headers["WWW-Authenticate"].startswith("Bearer")


def test_malformed_authorization_header_is_rejected(anonymous_client: TestClient) -> None:
    response = anonymous_client.post(
        "/v1/bazi/chart",
        json={"subject": SUBJECT},
        headers={"Authorization": "sk_test_development"},  # missing "Bearer "
    )
    assert response.status_code == 401


def test_unknown_key_is_rejected(anonymous_client: TestClient) -> None:
    response = anonymous_client.post(
        "/v1/bazi/chart",
        json={"subject": SUBJECT},
        headers={"Authorization": f"Bearer {generate_key()}"},
    )
    assert response.status_code == 401


def test_public_endpoints_need_no_key(anonymous_client: TestClient) -> None:
    """Health and the catalogue must answer before anyone has a key."""
    assert anonymous_client.get("/health").status_code == 200
    assert anonymous_client.get("/v1/meta/systems").status_code == 200


# --- Entitlements ----------------------------------------------------------


def test_plan_without_the_system_gets_403_not_402(
    anonymous_client: TestClient, store: KeyStore
) -> None:
    """Wrong plan and no credits are different problems with different fixes."""
    raw, _ = store.create(plan="starter", entitlements=["human_design"])
    headers = {"Authorization": f"Bearer {raw}"}

    allowed = anonymous_client.post(
        "/v1/human-design/chart", json={"subject": SUBJECT}, headers=headers
    )
    assert allowed.status_code == 200

    denied = anonymous_client.post(
        "/v1/vedic/chart", json={"subject": SUBJECT}, headers=headers
    )
    assert denied.status_code == 403
    error = denied.json()["error"]
    assert error["code"] == "SYSTEM_NOT_ENTITLED"
    assert error["systems"] == ["vedic"]
    assert "upgrade_url" in error, "a 403 without a way forward is a dead end"


def test_bundle_is_blocked_when_any_system_is_unentitled(
    anonymous_client: TestClient, store: KeyStore
) -> None:
    raw, _ = store.create(plan="starter", entitlements=["bazi"])
    response = anonymous_client.post(
        "/v1/profile/complete",
        json={"subject": SUBJECT},
        headers={"Authorization": f"Bearer {raw}"},
    )
    assert response.status_code == 403
    assert len(response.json()["error"]["systems"]) == 7


# --- Choosing systems (Starter) --------------------------------------------
#
# Starter sells "one system of your choice", so its keys start with nothing and
# the customer fills them in. That makes an empty entitlement list a normal
# state on this plan rather than a broken one, and the two have to be told
# apart: "your plan does not include Vedic" and "you have not chosen yet" look
# identical in the data and need opposite advice.


def test_unchosen_starter_key_is_told_to_choose_not_to_upgrade(
    anonymous_client: TestClient, store: KeyStore
) -> None:
    raw, _ = store.create(plan="starter")
    response = anonymous_client.post(
        "/v1/bazi/chart",
        json={"subject": SUBJECT},
        headers={"Authorization": f"Bearer {raw}"},
    )

    assert response.status_code == 403
    error = response.json()["error"]
    assert error["code"] == "SYSTEMS_NOT_CHOSEN"
    assert error["included_systems"] == 1
    # The fix is two clicks, not another invoice — so no upgrade link.
    assert "dashboard_url" in error
    assert "upgrade_url" not in error


def test_a_chosen_starter_key_works_and_stays_limited(
    anonymous_client: TestClient, store: KeyStore
) -> None:
    raw, record = store.create(plan="starter", entitlements=["bazi"])
    headers = {"Authorization": f"Bearer {raw}"}

    assert (
        anonymous_client.post(
            "/v1/bazi/chart", json={"subject": SUBJECT}, headers=headers
        ).status_code
        == 200
    )

    # Having chosen, the other systems are a genuine plan limit again — so the
    # advice flips back to upgrading.
    denied = anonymous_client.post(
        "/v1/vedic/chart", json={"subject": SUBJECT}, headers=headers
    )
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "SYSTEM_NOT_ENTITLED"
    assert record.entitlements == ["bazi"]


def test_customer_can_choose_and_rechoose_within_the_allowance(
    admin_client: TestClient, store: KeyStore
) -> None:
    """Sold as "one system of your choice", not "one system, once"."""
    _, record = store.create(plan="starter", user_id="acct-1")

    first = admin_client.patch(
        f"/admin/keys/{record.key_id}/systems",
        json={"user_id": "acct-1", "systems": ["bazi"]},
        headers=ADMIN,
    )
    assert first.status_code == 200, first.text
    assert first.json()["key"]["entitlements"] == ["bazi"]

    second = admin_client.patch(
        f"/admin/keys/{record.key_id}/systems",
        json={"user_id": "acct-1", "systems": ["vedic"]},
        headers=ADMIN,
    )
    assert second.status_code == 200
    assert record.entitlements == ["vedic"]


def test_choice_cannot_exceed_the_allowance(
    admin_client: TestClient, store: KeyStore
) -> None:
    _, record = store.create(plan="starter", user_id="acct-1")

    response = admin_client.patch(
        f"/admin/keys/{record.key_id}/systems",
        json={"user_id": "acct-1", "systems": ["bazi", "vedic"]},
        headers=ADMIN,
    )

    assert response.status_code == 400
    assert record.entitlements == [], "a rejected choice must change nothing"


def test_unknown_system_names_are_rejected(
    admin_client: TestClient, store: KeyStore
) -> None:
    """Otherwise a typo becomes a key entitled to a system that never runs."""
    _, record = store.create(plan="starter", user_id="acct-1")

    response = admin_client.patch(
        f"/admin/keys/{record.key_id}/systems",
        json={"user_id": "acct-1", "systems": ["astrology"]},
        headers=ADMIN,
    )

    assert response.status_code == 400
    assert record.entitlements == []


def test_choosing_is_refused_on_a_plan_that_grants_everything(
    admin_client: TestClient, store: KeyStore
) -> None:
    """All Access has nothing to choose; silently accepting would let a customer
    narrow their own key and then report it as systems going missing."""
    _, record = store.create(plan="all_access", user_id="acct-1")

    response = admin_client.patch(
        f"/admin/keys/{record.key_id}/systems",
        json={"user_id": "acct-1", "systems": ["bazi"]},
        headers=ADMIN,
    )

    assert response.status_code == 400
    assert record.allows("vedic"), "the key must be untouched"


def test_one_account_cannot_choose_systems_on_another_accounts_key(
    admin_client: TestClient, store: KeyStore
) -> None:
    """The ownership check is what keeps a panel bug from crossing accounts."""
    _, record = store.create(plan="starter", user_id="acct-1")

    response = admin_client.patch(
        f"/admin/keys/{record.key_id}/systems",
        json={"user_id": "acct-2", "systems": ["bazi"]},
        headers=ADMIN,
    )

    assert response.status_code == 404
    assert record.entitlements == []


# --- Payload depth ---------------------------------------------------------
#
# The free tier is bounded by depth and volume rather than by which systems it
# reaches: all eight stay open because that breadth is the reason developers
# try this API at all. What it must not hand out for nothing is the bulk
# historical export — the 100-year Dasha timeline, the Da Yun luck pillars.


def test_free_plan_can_still_read_every_system_at_standard_depth(
    anonymous_client: TestClient, store: KeyStore
) -> None:
    """The breadth promise has to survive the depth gate, or the gate is wrong."""
    raw, _ = store.create(plan="free")
    headers = {"Authorization": f"Bearer {raw}"}

    for path in ("/v1/vedic/chart", "/v1/human-design/chart", "/v1/bazi/chart"):
        response = anonymous_client.post(
            path, json={"subject": SUBJECT, "detail": "standard"}, headers=headers
        )
        assert response.status_code == 200, f"{path}: {response.text}"


def test_free_plan_is_refused_full_detail(
    anonymous_client: TestClient, store: KeyStore
) -> None:
    raw, _ = store.create(plan="free")
    response = anonymous_client.post(
        "/v1/vedic/chart",
        json={"subject": SUBJECT, "detail": "full"},
        headers={"Authorization": f"Bearer {raw}"},
    )

    assert response.status_code == 403
    error = response.json()["error"]
    assert error["code"] == "DETAIL_NOT_ENTITLED"
    assert error["detail_max"] == "standard"
    assert "upgrade_url" in error, "a 403 without a way forward is a dead end"


def test_refused_detail_costs_nothing(
    anonymous_client: TestClient, store: KeyStore
) -> None:
    """Same rule as every other rejection: we did not compute, so we do not charge."""
    raw, record = store.create(plan="free")
    before = record.credits_remaining

    anonymous_client.post(
        "/v1/profile/complete",
        json={"subject": SUBJECT, "detail": "full"},
        headers={"Authorization": f"Bearer {raw}"},
    )

    assert record.credits_remaining == before


def test_paid_plan_still_gets_full_detail(
    anonymous_client: TestClient, store: KeyStore
) -> None:
    raw, _ = store.create(plan="all_access")
    response = anonymous_client.post(
        "/v1/vedic/chart",
        json={"subject": SUBJECT, "detail": "full"},
        headers={"Authorization": f"Bearer {raw}"},
    )

    assert response.status_code == 200, response.text


# --- Transits --------------------------------------------------------------
#
# Priced per month because the scan is linear in the span (~67 ms/month), which
# makes it the heaviest call sold here — an eight-system bundle is ~41 ms total.
# It is also the only endpoint keyed to today's date, so it is the only one a
# client has a reason to call repeatedly for the same person.


def test_transits_cost_one_credit_per_month(
    anonymous_client: TestClient, store: KeyStore
) -> None:
    raw, record = store.create(plan="all_access")
    before = record.credits_remaining

    response = anonymous_client.post(
        "/v1/transits/windows",
        json={"subject": SUBJECT, "months": 3},
        headers={"Authorization": f"Bearer {raw}"},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["meta"]["credits_charged"] == 3
    assert before - record.credits_remaining == 3
    assert body["meta"]["scan"]["months"] == 3
    assert isinstance(body["transit_windows"], list)


def test_transits_are_refused_on_the_free_plan(
    anonymous_client: TestClient, store: KeyStore
) -> None:
    """A natal chart is computed once and cached forever; a transit scan is the
    only call a free key would repeat indefinitely."""
    raw, record = store.create(plan="free")
    before = record.credits_remaining

    response = anonymous_client.post(
        "/v1/transits/windows",
        json={"subject": SUBJECT, "months": 6},
        headers={"Authorization": f"Bearer {raw}"},
    )

    assert response.status_code == 403
    error = response.json()["error"]
    assert error["code"] == "TRANSITS_NOT_ENTITLED"
    assert "upgrade_url" in error
    assert record.credits_remaining == before, "a refusal must not be charged"


def test_free_plan_keeps_its_natal_systems_when_transits_are_refused(
    anonymous_client: TestClient, store: KeyStore
) -> None:
    """The gate is on one endpoint, not on the plan's usefulness."""
    raw, _ = store.create(plan="free")
    headers = {"Authorization": f"Bearer {raw}"}

    assert (
        anonymous_client.post(
            "/v1/transits/windows", json={"subject": SUBJECT}, headers=headers
        ).status_code
        == 403
    )
    assert (
        anonymous_client.post(
            "/v1/western/natal", json={"subject": SUBJECT}, headers=headers
        ).status_code
        == 200
    )


@pytest.mark.parametrize("months", [0, -1, 25, 600])
def test_transit_span_is_bounded(
    anonymous_client: TestClient, store: KeyStore, months: int
) -> None:
    """600 months would hold the single vCPU for about forty seconds."""
    raw, _ = store.create(plan="all_access")
    response = anonymous_client.post(
        "/v1/transits/windows",
        json={"subject": SUBJECT, "months": months},
        headers={"Authorization": f"Bearer {raw}"},
    )
    # 400, not 422: the range is a schema rule, and this API reserves 422 for
    # inputs the engine rejects (timezone, DST gap, date out of range).
    assert response.status_code == 400


def test_longer_scan_can_return_more_windows(
    anonymous_client: TestClient, store: KeyStore
) -> None:
    """max_windows is exposed precisely so paying for more months buys more.

    With the cap left at its default, a long scan truncates to the same list a
    short one returns — which is what makes charging by the month defensible
    only when the client can raise it.
    """
    raw, _ = store.create(plan="business")
    headers = {"Authorization": f"Bearer {raw}"}

    capped = anonymous_client.post(
        "/v1/transits/windows",
        json={"subject": SUBJECT, "months": 24, "max_windows": 20},
        headers=headers,
    ).json()["transit_windows"]
    raised = anonymous_client.post(
        "/v1/transits/windows",
        json={"subject": SUBJECT, "months": 24, "max_windows": 100},
        headers=headers,
    ).json()["transit_windows"]

    assert len(capped) == 20
    assert len(raised) > len(capped)


# --- Credits ---------------------------------------------------------------


def test_credits_are_deducted(client: TestClient) -> None:
    before = client.get("/v1/meta/usage").json()["credits_remaining"]
    client.post("/v1/profile/complete", json={"subject": SUBJECT})
    after = client.get("/v1/meta/usage").json()["credits_remaining"]

    assert before - after == 6, "bundle should cost exactly the advertised 6 credits"


def test_vedic_costs_more_than_a_light_system(client: TestClient) -> None:
    """Pricing follows measured CPU cost: Vedic is ~30 ms, BaZi is <1 ms."""
    start = client.get("/v1/meta/usage").json()["credits_remaining"]
    client.post("/v1/bazi/chart", json={"subject": SUBJECT})
    after_bazi = client.get("/v1/meta/usage").json()["credits_remaining"]
    client.post("/v1/vedic/chart", json={"subject": SUBJECT})
    after_vedic = client.get("/v1/meta/usage").json()["credits_remaining"]

    assert start - after_bazi == 1
    assert after_bazi - after_vedic == 2


def test_failed_request_is_not_charged(client: TestClient) -> None:
    """A bad timezone is our validation, not the client's consumption."""
    before = client.get("/v1/meta/usage").json()["credits_remaining"]
    response = client.post(
        "/v1/vedic/chart", json={"subject": {**SUBJECT, "timezone": "Mars/Olympus"}}
    )
    after = client.get("/v1/meta/usage").json()["credits_remaining"]

    assert response.status_code == 422
    assert before == after


def test_exhausted_credits_give_402_with_instructions(
    anonymous_client: TestClient, store: KeyStore
) -> None:
    """The message is written for a model to relay, not just for a log."""
    raw, record = store.create(plan="free")
    record.credits_used = record.credits_limit

    response = anonymous_client.post(
        "/v1/bazi/chart",
        json={"subject": SUBJECT},
        headers={"Authorization": f"Bearer {raw}"},
    )

    assert response.status_code == 402
    error = response.json()["error"]
    assert error["code"] == "INSUFFICIENT_CREDITS"
    assert error["credits_remaining"] == 0
    assert "upgrade_url" in error
    assert "do not invent a result" in error["message"]


def test_response_reports_the_running_balance(client: TestClient) -> None:
    payload = client.post("/v1/bazi/chart", json={"subject": SUBJECT}).json()
    assert payload["meta"]["credits_charged"] == 1
    assert payload["meta"]["credits_remaining"] > 0


# --- Rate limiting ---------------------------------------------------------


def test_rate_limit_triggers_with_retry_after(
    anonymous_client: TestClient, store: KeyStore
) -> None:
    raw, record = store.create(plan="free")  # 10 requests per minute
    headers = {"Authorization": f"Bearer {raw}"}

    for _ in range(record.rate_limit_rpm):
        assert anonymous_client.get("/v1/meta/usage", headers=headers).status_code == 200

    limited = anonymous_client.get("/v1/meta/usage", headers=headers)
    assert limited.status_code == 429
    assert limited.json()["error"]["code"] == "RATE_LIMITED"
    assert int(limited.headers["Retry-After"]) > 0


def test_rate_limits_are_per_key(anonymous_client: TestClient, store: KeyStore) -> None:
    """One noisy customer must not throttle another."""
    noisy_raw, noisy = store.create(plan="free")
    quiet_raw, _ = store.create(plan="free")

    for _ in range(noisy.rate_limit_rpm + 1):
        anonymous_client.get(
            "/v1/meta/usage", headers={"Authorization": f"Bearer {noisy_raw}"}
        )

    response = anonymous_client.get(
        "/v1/meta/usage", headers={"Authorization": f"Bearer {quiet_raw}"}
    )
    assert response.status_code == 200


# --- Usage events ----------------------------------------------------------


def test_usage_events_contain_no_personal_data(client: TestClient, store: KeyStore) -> None:
    """§7.2: metrics only. Birth data must never reach storage or logs."""
    client.post("/v1/profile/complete", json={"subject": SUBJECT})

    assert store.usage_events
    for event in store.usage_events:
        serialised = repr(event)
        assert SUBJECT["birth_date"] not in serialised
        assert SUBJECT["full_name"] not in serialised
        assert str(SUBJECT["latitude"]) not in serialised


def test_usage_endpoint_reports_consumption(client: TestClient) -> None:
    client.post("/v1/bazi/chart", json={"subject": SUBJECT})
    client.post("/v1/bazi/chart", json={"subject": SUBJECT})  # cache hit

    payload = client.get("/v1/meta/usage").json()
    assert payload["requests_total"] == 2
    assert payload["cache_hit_rate"] == 0.5
    assert payload["recent"][-1]["endpoint"] == "/v1/bazi/chart"
    assert payload["recent"][-1]["request_id"].startswith("req_")


def test_cached_responses_are_still_charged(client: TestClient) -> None:
    """The client got the answer they asked for; the saving is ours, not theirs."""
    client.post("/v1/bazi/chart", json={"subject": SUBJECT})
    before = client.get("/v1/meta/usage").json()["credits_remaining"]
    payload = client.post("/v1/bazi/chart", json={"subject": SUBJECT}).json()
    after = client.get("/v1/meta/usage").json()["credits_remaining"]

    assert payload["meta"]["cached"] is True
    assert before - after == 1


@pytest.mark.parametrize("plan", ["free", "starter", "all_access", "business"])
def test_every_plan_is_usable(store: KeyStore, plan: str) -> None:
    """Guard against a pricing edit that leaves a plan with no credits or no limit."""
    _, record = store.create(plan=plan)
    assert record.credits_limit > 0
    assert record.rate_limit_rpm > 0
