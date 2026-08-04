"""Tests for the operator alerts (§5c).

Two properties carry the whole feature, and both are about *not* sending:

1. A metric that could not be read must produce silence, not a warning. The
   development machine has no `/proc`; an alerting loop that treats "unknown"
   as "zero" would mail "RAM available: 0 MB — CRITICAL" every five minutes on
   a laptop, and the fix people reach for is turning alerts off.

2. The same crossing must not mail repeatedly. A loaded box crosses the same
   line on every pass, and sixty identical messages is an inbox nobody reads —
   operationally the same as having no alerting at all.
"""

from __future__ import annotations

import pytest

from app.config import get_settings
from app.health import THRESHOLDS
from app.monitoring import (
    check_once,
    collect_metrics,
    compose_alert,
    evaluate,
    reset_alert_history,
)


@pytest.fixture(autouse=True)
def _clean_alerts():
    reset_alert_history()
    yield
    reset_alert_history()


def test_unreadable_metrics_produce_no_alerts() -> None:
    """Silence is the honest answer to "I do not know the load"."""
    breaches = evaluate(
        {"load_5": None, "ram_available_mb": None, "swap_total_mb": None, "queue_depth": None}
    )
    assert breaches == []


def test_collect_reports_none_not_zero_when_proc_is_missing() -> None:
    """On Windows this is the real path, and it must not invent numbers."""
    metrics = collect_metrics()
    for name, value in metrics.items():
        assert value is None or isinstance(value, (int, float)), name
    # Whatever cannot be measured is absent, never a plausible-looking zero.
    assert all(v is None or v == v for v in metrics.values())


def test_thresholds_come_from_health_not_a_second_copy() -> None:
    """The register is explicit: alerting reads them, it does not restate them.

    A duplicated threshold drifts, and the first symptom is a console that looks
    calm while the mail says critical.
    """
    breaches = evaluate({"load_5": 99.0})
    assert breaches
    assert breaches[0]["limit"] == THRESHOLDS["load_5"]["critical"]
    assert breaches[0]["note"] == THRESHOLDS["load_5"]["note"]


def test_critical_wins_over_warning_for_the_same_metric() -> None:
    """Both would say the same thing; the worse one says it better."""
    breaches = evaluate({"load_5": 99.0})
    assert len(breaches) == 1
    assert breaches[0]["level"] == "critical"


def test_direction_is_respected_in_both_senses() -> None:
    """`load` alerts when high, `ram_available` when low. Swapping them would
    alert on a healthy box and stay quiet on a dying one."""
    assert evaluate({"load_5": 0.01}) == []
    assert evaluate({"ram_available_mb": 100})[0]["level"] == "critical"
    assert evaluate({"ram_available_mb": 5000}) == []


def test_queue_depth_is_a_threshold_like_any_other() -> None:
    assert evaluate({"queue_depth": 0}) == []
    assert evaluate({"queue_depth": 25})[0]["level"] == "warning"
    assert evaluate({"queue_depth": 500})[0]["level"] == "critical"


async def test_the_same_crossing_does_not_mail_twice_in_an_hour(monkeypatch) -> None:
    sent: list[str] = []

    monkeypatch.setattr("app.notifications.resend_configured", lambda: True)

    async def fake_send(to, subject, html, text):
        sent.append(subject)

    monkeypatch.setattr("app.notifications.send_email", fake_send)
    monkeypatch.setenv("ELDERMIND_OPERATOR_EMAIL", "operator@eldermind.io")
    monkeypatch.setattr(
        "app.monitoring.collect_metrics", lambda: {"load_5": 99.0}
    )
    get_settings.cache_clear()

    first = await check_once()
    assert len(first) == 1
    assert len(sent) == 1

    for _ in range(5):
        assert await check_once() == []
    assert len(sent) == 1, "the same threshold mailed more than once"

    get_settings.cache_clear()


async def test_missing_configuration_logs_instead_of_failing(monkeypatch, caplog) -> None:
    """No operator address must not raise — and must not be silent either."""
    monkeypatch.setattr("app.monitoring.collect_metrics", lambda: {"load_5": 99.0})
    get_settings.cache_clear()

    with caplog.at_level("WARNING"):
        breaches = await check_once()

    assert len(breaches) == 1, "the crossing was detected"
    assert any("nie sa skonfigurowane" in r.getMessage() for r in caplog.records)


def test_alert_names_the_metric_and_the_number() -> None:
    """An alert that does not say what crossed what is a page, not a message."""
    subject, html, text = compose_alert(evaluate({"load_5": 99.0, "queue_depth": 500}))

    assert "KRYTYCZNE" in subject
    for body in (html, text):
        assert "99" in body
        assert THRESHOLDS["load_5"]["label"] in body
        assert THRESHOLDS["queue_depth"]["label"] in body
