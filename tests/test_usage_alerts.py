"""Usage notifications at 80% and 100% (§5.6).

The property that matters is not "an email was sent" — it is "an email was sent
*once*". A customer who is over 80% keeps making calls, and the naive version of
this feature mails them on every single one.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.auth import get_store
from app.config import get_settings
from app.notifications import notify_usage_if_crossed, thresholds_crossed
from tests.conftest import SUBJECT

USER = "11111111-2222-3333-4444-555555555555"


def key_at(store, percent: int):
    """A key that has used `percent` of an all-access allowance."""
    _, record = store.create(name="klient", plan="all_access", user_id=USER)
    record.credits_used = int(record.credits_limit * percent / 100)
    return record


def test_nothing_below_the_first_threshold(store):
    assert thresholds_crossed(key_at(store, 79)) == []


def test_eighty_percent_crosses_once(store):
    record = key_at(store, 85)

    assert notify_usage_if_crossed(record) == [80]
    # The same key, ten more calls, still over 80%: no second announcement.
    assert notify_usage_if_crossed(record) == []
    assert record.usage_alerts_sent == [80]


def test_a_single_large_call_can_cross_both(store):
    """One bundle call takes 6 credits; a key near the line can go from under
    80% to over 100% in one step, and both messages are still owed."""
    record = key_at(store, 100)

    assert notify_usage_if_crossed(record) == [80, 100]


def test_the_next_period_announces_again(store):
    """Cleared by the period roll, so a customer who overruns two months running
    hears about it twice — not once, ever."""
    record = key_at(store, 100)
    notify_usage_if_crossed(record)

    record.period_start = datetime.now(timezone.utc) - timedelta(days=40)
    record.period_end = datetime.now(timezone.utc) - timedelta(days=10)
    store.roll_period_if_due(record)
    record.credits_used = record.credits_limit

    assert record.usage_alerts_sent == []
    assert notify_usage_if_crossed(record) == [80, 100]


def test_thresholds_are_tracked_even_without_resend(store, monkeypatch):
    """Marking still happens with no mail provider configured.

    Otherwise the day RESEND_API_KEY is filled in, every account already over
    the line gets a burst of backdated warnings about a period that is half
    over.
    """
    monkeypatch.delenv("ELDERMIND_RESEND_API_KEY", raising=False)
    get_settings.cache_clear()
    record = key_at(store, 90)

    assert notify_usage_if_crossed(record) == [80]
    assert record.usage_alerts_sent == [80]


def test_the_email_is_written_in_the_key_owners_language(store):
    """A key minted from `/en/dashboard` must not get a Polish email.

    The language lives on the key because this service has no user table — it
    knows a key and nothing else about the person holding it.
    """
    from app.notifications import _compose

    _, polish = store.create(name="pl", plan="all_access", user_id=USER, locale="pl")
    _, english = store.create(name="en", plan="all_access", user_id=USER, locale="en")

    assert "Wyczerpałeś" in _compose(polish, 100)[0]
    assert "credits are used up" in _compose(english, 100)[0]
    assert "You have used 80%" in _compose(english, 80)[0]


def test_the_email_links_to_the_dashboard_in_that_language(store, monkeypatch):
    """Answering "you have run out" with a page in the wrong language would
    undo the point of translating the message at all."""
    from app.notifications import _compose

    monkeypatch.setenv("ELDERMIND_DASHBOARD_URL", "https://eldermind.io/pl/dashboard")
    get_settings.cache_clear()
    _, english = store.create(name="en", plan="all_access", user_id=USER, locale="en")

    assert "/en/dashboard" in _compose(english, 80)[2]


def test_an_unknown_locale_falls_back_rather_than_being_stored(store):
    """`de` is not a language we can write in. Storing it would leave the key
    looking supported until somebody hit their limit and got nothing."""
    _, record = store.create(name="de", plan="free", user_id=USER, locale="de-DE")
    assert record.locale == "pl"

    _, british = store.create(name="gb", plan="free", user_id=USER, locale="en-GB")
    assert british.locale == "en"


def test_charging_through_the_api_marks_the_threshold(client, store):
    """The check lives in `record_call`, so it fires for REST and MCP alike
    rather than being wired into individual endpoints."""
    record = store.verify("sk_test_development")
    record.credits_used = record.credits_limit - 1

    response = client.post("/v1/numerology/profile", json={"subject": SUBJECT})

    assert response.status_code == 200
    assert 80 in record.usage_alerts_sent
    assert 100 in record.usage_alerts_sent
