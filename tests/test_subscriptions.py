"""Subscriptions (Faza 9, §5.6).

Every webhook delivery in here is a fixture. The LemonSqueezy store has not
passed audit, so no subscription product exists and no real checkout can be
run — but none of that is needed to prove this code correct. What the service
sees is a signed JSON body, and a signed JSON body is something a test can
produce.

The properties worth holding, in the order they cost money if broken:

1. A replayed `subscription_payment_success` must not zero credits twice.
2. Cancelling must not take away a period the customer paid for.
3. Losing a subscription must downgrade, never revoke.
4. A configured variant must point at a plan that exists and grants something.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.auth import PLANS, add_month, get_store
from app.config import get_settings
from app.subscriptions import (
    VariantConfigError,
    apply_subscription_event,
    get_subscription_store,
    parse_variants,
    variant_for,
)

#: What the environment will hold once the store is approved. Four variants:
#: two plans, two billing cycles each. `starter` deliberately has none — §5.3
#: sells it as "one system of your choice" and that screen does not exist yet.
VARIANTS = (
    "all_access:monthly=800001,all_access:yearly=800002,"
    "business:monthly=800003,business:yearly=800004"
)

ADMIN_KEY = "admin-secret-for-tests"
ADMIN = {"Authorization": f"Bearer {ADMIN_KEY}"}
USER = "11111111-2222-3333-4444-555555555555"


@pytest.fixture
def configured(monkeypatch):
    """The service as it will run once the variants are pasted in."""
    monkeypatch.setenv("ELDERMIND_LEMONSQUEEZY_VARIANTS", VARIANTS)
    monkeypatch.setenv("ELDERMIND_ADMIN_API_KEY", ADMIN_KEY)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def event(name: str, **overrides):
    """One webhook delivery, already unpacked the way the route receives it."""
    body = {
        "event_key": f"evt-{name}",
        "event_name": name,
        "subscription_id": "sub_1",
        "variant_id": "800001",
        "user_id": USER,
        "email": "klient@example.com",
        "status": "active",
        "customer_id": "cus_1",
        "renews_at": "2026-09-03T10:00:00.000000Z",
        "amount_cents": 14900,
        "currency": "PLN",
    }
    body.update(overrides)
    return body


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def test_every_configured_variant_points_at_a_real_plan():
    """The check the phase brief asks for, run against the real `PLANS`.

    This is the test that stops the price list from drifting apart across the
    three places it lives. `PLANS` is the source of truth because the API is
    what enforces a plan; if a variant here names something `PLANS` does not
    have, a paying customer lands on the free tier and finds out before we do.
    """
    variants = parse_variants(VARIANTS)

    assert len(variants) == 4
    for variant in variants.values():
        assert variant.plan in PLANS
        assert PLANS[variant.plan]["entitlements"], (
            f"Plan {variant.plan} nie daje dostepu do zadnego systemu"
        )
        assert variant.billing_cycle in ("monthly", "yearly")


def test_both_billing_cycles_are_reachable(configured):
    """Annual is a separate variant, not a discount flag — the owner asked for
    both on day one, so both have to resolve."""
    assert variant_for("all_access", "monthly").variant_id == "800001"
    assert variant_for("all_access", "yearly").variant_id == "800002"
    assert variant_for("starter", "monthly") is None


@pytest.mark.parametrize(
    "raw, fragment",
    [
        ("all_access=800001", "plan:cykl=id_wariantu"),
        ("all_access:weekly=800001", "cykl rozliczeniowy"),
        ("premium:monthly=800001", "ktorego nie ma"),
        ("all_access:monthly=1,business:monthly=1", "dwa razy"),
    ],
)
def test_broken_configuration_fails_loudly(raw, fragment):
    with pytest.raises(VariantConfigError) as failure:
        parse_variants(raw)
    assert fragment in str(failure.value)


def test_a_plan_granting_nothing_at_all_is_still_unsellable():
    """The guard that used to block Starter, narrowed rather than removed.

    Starter passes now because its emptiness is deliberate — it sells a choice,
    and the customer fills the key from the dashboard. A plan that is empty with
    no way to fill it would still take money and answer 403 on every call, so
    that case has to keep failing.
    """
    hollow = {
        "hollow": {
            "credits": 1_000,
            "rate_limit_rpm": 10,
            "entitlements": [],
            "included_systems": None,
        }
    }

    with pytest.raises(VariantConfigError) as failure:
        parse_variants("hollow:monthly=800009", plans=hollow)
    assert "403 na kazdym endpoincie" in str(failure.value)


def test_starter_is_sellable_now_that_its_systems_can_be_chosen():
    """The pick-a-system endpoint is what unblocked this.

    Kept as a test rather than deleted with the old one: this is the assertion
    that would catch someone reverting `included_systems` and quietly making a
    plan on the price list unsellable again.
    """
    variants = parse_variants("starter:monthly=800009")

    assert variants["800009"].plan == "starter"


def test_no_configuration_means_the_module_is_off(client):
    """An empty variant list disables subscriptions and leaves everything else
    alone — the same deny-by-default shape as `admin_api_key`."""
    assert parse_variants("") == {}


# ---------------------------------------------------------------------------
# Applying events
# ---------------------------------------------------------------------------


async def test_payment_puts_the_plan_on_the_key(configured, client):
    store = get_store()
    _, key = store.create(name="klient", plan="free", user_id=USER)

    outcome = await apply_subscription_event(**event("subscription_created"))

    assert outcome["applied"] is True
    assert key.plan == "all_access"
    assert key.credits_limit == PLANS["all_access"]["credits"]
    assert key.rate_limit_rpm == PLANS["all_access"]["rate_limit_rpm"]
    assert key.entitlements == ["*"]


async def test_a_replayed_payment_does_not_zero_credits_twice(configured):
    """The failure this whole table exists to prevent.

    LemonSqueezy retries. If the second delivery of the same
    `subscription_payment_success` reset the counter, a customer who had spent
    half their month's credits would silently get them back — and, worse, the
    same mechanism would fire on every retry of any renewal.
    """
    store = get_store()
    _, key = store.create(name="klient", plan="free", user_id=USER)

    delivery = event("subscription_payment_success")
    first = await apply_subscription_event(**delivery)
    key.credits_used = 12_000

    second = await apply_subscription_event(**delivery)

    assert first["applied"] is True
    assert second == {
        "applied": False,
        "reason": "duplicate",
        "subscription_id": "sub_1",
    }
    assert key.credits_used == 12_000


async def test_renewal_resets_credits_and_starts_a_monthly_window(configured):
    store = get_store()
    _, key = store.create(name="klient", plan="free", user_id=USER)
    await apply_subscription_event(**event("subscription_created"))
    key.credits_used = 20_000

    await apply_subscription_event(
        **event("subscription_payment_success", event_key="evt-renewal")
    )

    assert key.credits_used == 0
    # A month, not a year, even for an annual subscription — §5.3 sells credits
    # per month and LemonSqueezy only charges an annual customer once.
    assert key.period_end == add_month(key.period_start)


async def test_annual_subscription_still_gets_a_monthly_window(configured):
    store = get_store()
    _, key = store.create(name="klient", plan="free", user_id=USER)

    await apply_subscription_event(
        **event("subscription_created", variant_id="800002")
    )

    assert key.plan == "all_access"
    assert (key.period_end - key.period_start) <= timedelta(days=31)


async def test_cancelling_keeps_the_plan_that_was_paid_for(configured):
    """Cancelled is not expired. LemonSqueezy marks a subscription cancelled the
    moment the customer clicks, but they keep the period they bought."""
    store = get_store()
    _, key = store.create(name="klient", plan="free", user_id=USER)
    await apply_subscription_event(**event("subscription_created"))

    ends = (datetime.now(timezone.utc) + timedelta(days=20)).isoformat()
    await apply_subscription_event(
        **event("subscription_cancelled", status="cancelled", ends_at=ends)
    )

    assert key.plan == "all_access"
    assert get_subscription_store().get("sub_1").status == "cancelled"


async def test_expiry_downgrades_and_never_revokes(configured):
    """Someone who stopped paying is not a security incident (§4 of the brief).

    Their integration keeps working on the free allowance, which is also the
    only thing that can invite them back on its own.
    """
    store = get_store()
    _, key = store.create(name="klient", plan="free", user_id=USER)
    await apply_subscription_event(**event("subscription_created"))

    await apply_subscription_event(
        **event("subscription_expired", status="expired")
    )

    assert key.plan == "free"
    assert key.credits_limit == PLANS["free"]["credits"]
    assert key.revoked_at is None


async def test_failed_payment_changes_nothing_immediately(configured):
    """§5.6: LemonSqueezy owns the retry schedule and tells us with
    `subscription_expired` when it has actually given up."""
    store = get_store()
    _, key = store.create(name="klient", plan="free", user_id=USER)
    await apply_subscription_event(**event("subscription_created"))

    await apply_subscription_event(
        **event("subscription_payment_failed", status="past_due")
    )

    assert key.plan == "all_access"


async def test_business_gets_a_recorded_grace_window(configured):
    store = get_store()
    store.create(name="klient", plan="free", user_id=USER)
    await apply_subscription_event(
        **event("subscription_created", variant_id="800003")
    )

    await apply_subscription_event(
        **event(
            "subscription_payment_failed", variant_id="800003", status="past_due"
        )
    )

    record = get_subscription_store().get("sub_1")
    assert record.plan == "business"
    assert record.grace_until is not None


async def test_an_account_without_a_key_gets_one(configured):
    """A customer who has just paid should find a working key, not an
    instruction to go and create one."""
    store = get_store()
    assert store.for_user(USER) == []

    outcome = await apply_subscription_event(**event("subscription_created"))

    keys = store.for_user(USER)
    assert len(keys) == 1
    assert keys[0].plan == "all_access"
    assert outcome["key_id"] == keys[0].key_id


async def test_unknown_variant_changes_nothing(configured):
    """A product we do not sell must not be guessed into a plan."""
    store = get_store()
    _, key = store.create(name="klient", plan="free", user_id=USER)

    outcome = await apply_subscription_event(
        **event("subscription_created", variant_id="999999")
    )

    assert outcome["reason"] == "unknown_variant"
    assert key.plan == "free"


async def test_a_failed_mint_raises_instead_of_claiming_the_account_is_unknown(
    configured, monkeypatch
):
    """The bug the first live run found.

    Minting swallowed its exceptions and returned None, which the caller read as
    "we do not know whose payment this is". The webhook then answered HTTP 200
    with `unmatched_account`, so LemonSqueezy never retried — a customer who had
    just paid would sit on the free tier, and the log would blame a missing
    `user_id` that was present all along.

    Two properties are asserted here because both were wrong: the failure must
    surface, and the event claim must be released so the retry can be honoured.
    """
    import app.subscriptions as subscriptions

    async def exploding_mint(*args, **kwargs):
        raise RuntimeError("baza odrzucila wstawke")

    monkeypatch.setattr(subscriptions, "_mint_key_for", exploding_mint)

    with pytest.raises(RuntimeError):
        await apply_subscription_event(**event("subscription_created"))

    # The claim was dropped, so the retry gets a fair go rather than being
    # dismissed as a duplicate of a delivery that achieved nothing.
    assert not get_subscription_store().seen("evt-subscription_created")


async def test_unmatched_account_is_recorded_but_not_applied(configured):
    """No `user_id` means we cannot know whose plan this is. The payment is
    recorded so the operator can see it; nothing is granted on a guess."""
    outcome = await apply_subscription_event(
        **event("subscription_created", user_id=None)
    )

    assert outcome["reason"] == "unmatched_account"
    assert get_subscription_store().get("sub_1") is not None


async def test_module_off_by_default(client):
    """No configuration, no subscriptions — and no crash."""
    outcome = await apply_subscription_event(**event("subscription_created"))
    assert outcome == {"applied": False, "reason": "subscriptions_disabled"}


# ---------------------------------------------------------------------------
# The monthly credit window
# ---------------------------------------------------------------------------


def test_period_rolls_forward_and_zeroes_the_counter(store):
    """The lazy reset. No scheduler exists in this service, and a job that fails
    to run would be a customer who silently stops being able to make calls."""
    _, key = store.create(name="klient", plan="all_access", user_id=USER)
    key.credits_used = 9_000
    key.period_start = datetime.now(timezone.utc) - timedelta(days=40)
    key.period_end = datetime.now(timezone.utc) - timedelta(days=10)

    assert store.roll_period_if_due(key) is True
    assert key.credits_used == 0
    assert key.period_end > datetime.now(timezone.utc)


def test_period_does_not_roll_early(store):
    _, key = store.create(name="klient", plan="all_access", user_id=USER)
    key.credits_used = 9_000

    assert store.roll_period_if_due(key) is False
    assert key.credits_used == 9_000


def test_a_key_idle_for_months_lands_in_the_current_window(store):
    """Rolling one step would leave the window in the past and reset again on
    the next call. The loop puts it where `now` actually is."""
    _, key = store.create(name="klient", plan="free", user_id=USER)
    key.period_start = datetime.now(timezone.utc) - timedelta(days=200)
    key.period_end = datetime.now(timezone.utc) - timedelta(days=170)

    store.roll_period_if_due(key)

    now = datetime.now(timezone.utc)
    assert key.period_start <= now < key.period_end


def test_add_month_clamps_to_a_shorter_month():
    assert add_month(datetime(2026, 1, 31, tzinfo=timezone.utc)) == datetime(
        2026, 2, 28, tzinfo=timezone.utc
    )
    assert add_month(datetime(2026, 12, 15, tzinfo=timezone.utc)) == datetime(
        2027, 1, 15, tzinfo=timezone.utc
    )


# ---------------------------------------------------------------------------
# The endpoints the panels call
# ---------------------------------------------------------------------------


def test_dashboard_works_for_someone_who_never_paid(configured, client):
    """Everybody is this customer today. The empty shape is the one that has to
    be right first."""
    response = client.get(f"/admin/subscriptions?user_id={USER}", headers=ADMIN)

    body = response.json()
    assert response.status_code == 200
    assert body["subscription"] is None
    assert body["enabled"] is True
    assert [plan["plan"] for plan in body["available"]] == ["all_access", "business"]
    assert body["available"][0]["variants"] == {
        "monthly": "800001",
        "yearly": "800002",
    }


def test_dashboard_says_so_when_subscriptions_are_off(client, monkeypatch):
    monkeypatch.setenv("ELDERMIND_ADMIN_API_KEY", ADMIN_KEY)
    get_settings.cache_clear()

    body = client.get(f"/admin/subscriptions?user_id={USER}", headers=ADMIN).json()

    assert body["enabled"] is False
    assert body["available"] == []


def test_apply_endpoint_is_idempotent_over_http(configured, client):
    get_store().create(name="klient", plan="free", user_id=USER)
    delivery = event("subscription_payment_success")

    first = client.post(
        "/admin/console/subscriptions/apply", json=delivery, headers=ADMIN
    ).json()
    second = client.post(
        "/admin/console/subscriptions/apply", json=delivery, headers=ADMIN
    ).json()

    assert first["applied"] is True
    assert first["key"]["plan"] == "all_access"
    assert second["applied"] is False
    assert second["reason"] == "duplicate"


def test_apply_requires_an_event_key(configured, client):
    response = client.post(
        "/admin/console/subscriptions/apply",
        json={"event_key": "  ", "event_name": "subscription_created", "subscription_id": "x"},
        headers=ADMIN,
    )
    assert response.status_code == 400


def test_apply_refuses_without_the_admin_credential(configured, client):
    response = client.post(
        "/admin/console/subscriptions/apply",
        json=event("subscription_created"),
        headers={"Authorization": "Bearer sk_test_development"},
    )
    assert response.status_code == 401


def test_operator_view_lists_payers_and_configuration(configured, client):
    get_store().create(name="klient", plan="free", user_id=USER)
    client.post(
        "/admin/console/subscriptions/apply",
        json=event("subscription_created"),
        headers=ADMIN,
    )

    body = client.get("/admin/console/subscriptions", headers=ADMIN).json()

    assert body["enabled"] is True
    assert len(body["subscriptions"]) == 1
    assert body["subscriptions"][0]["plan"] == "all_access"
    assert body["subscriptions"][0]["key_prefix"].startswith("sk_")
    assert len(body["variants"]) == 4


def test_revenue_is_null_before_anyone_pays(configured, client):
    """The rule from phase 8, carried forward: a dash means "nothing to show",
    and that is not the same statement as "0,00 zl"."""
    tiles = client.get("/admin/console/stats", headers=ADMIN).json()["tiles"]
    assert tiles["revenue_mtd"] is None


def test_revenue_counts_payments_not_plans(configured, client):
    """Summing the plans on keys would count a comped upgrade as money."""
    get_store().create(name="klient", plan="free", user_id=USER)
    client.post(
        "/admin/console/subscriptions/apply",
        json=event("subscription_created"),
        headers=ADMIN,
    )
    client.post(
        "/admin/console/subscriptions/apply",
        json=event("subscription_payment_success", event_key="evt-pay-1"),
        headers=ADMIN,
    )

    revenue = client.get("/admin/console/stats", headers=ADMIN).json()["tiles"][
        "revenue_mtd"
    ]

    # Only the payment event carries money; `subscription_created` does not.
    assert revenue == {"amount_cents": 14900, "currency": "PLN", "payments": 1}
