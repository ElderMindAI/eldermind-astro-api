"""Operator alerts: mail when the box is in trouble (§5c, §6.5).

**Why a loop in this process and not a cron job.** A cron entry would be a
second place that knows the thresholds, the mail credentials and how to reach
the service. This process already has all three, already runs continuously, and
already sends mail to customers. The loop costs one sleeping task.

**Why the thresholds are not defined here.** They live in `app.health.THRESHOLDS`
and are also what `GET /admin/console/health` returns, so the page and the alert
draw their warning lines from one definition. A second copy would drift, and the
first sign of that would be a dashboard that looks calm while the mail says
"critical" — the exact failure that makes people stop trusting alerts.

**Anti-spam is per threshold, not global.** Once an hour per crossing. A machine
under load crosses the same line every time it is polled, and an inbox with
sixty identical "load is high" messages is one nobody reads, which is
indistinguishable from having no alerting at all.

**Nothing here may take the service down.** Every failure is logged and
swallowed. An alert about a struggling box that itself struggles must not be the
thing that pushes it over.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from app.config import get_settings
from app.health import THRESHOLDS, read_system_health
from app.jobs import queue_health

logger = logging.getLogger(__name__)

#: When each threshold was last mailed about, by `f"{metric}:{level}"`.
_last_sent: dict[str, float] = {}


def reset_alert_history() -> None:
    """Forget what has been sent. For tests."""
    _last_sent.clear()


def collect_metrics() -> dict[str, float | None]:
    """Current values for everything `THRESHOLDS` describes.

    `None` for anything unreadable — never a zero. On Windows there is no
    `/proc`, and reporting `load_5 = 0.0` there would be a calm-looking lie;
    the same applies to a queue whose Redis is unreachable.
    """
    system = read_system_health()
    queue = queue_health()

    readable = bool(system.get("available"))
    return {
        "load_5": system.get("load_5") if readable else None,
        "ram_available_mb": system.get("ram_available_mb") if readable else None,
        "swap_total_mb": system.get("swap_total_mb") if readable else None,
        "queue_depth": queue.get("depth"),
    }


def evaluate(metrics: dict[str, float | None]) -> list[dict[str, Any]]:
    """Which thresholds are currently crossed, worst level first.

    A metric that could not be read produces no alert. That is deliberate: the
    honest response to "I do not know the load" is silence, not a warning about
    a number nobody measured.
    """
    breaches: list[dict[str, Any]] = []

    for metric, rule in THRESHOLDS.items():
        value = metrics.get(metric)
        if value is None:
            continue

        above = rule["direction"] == "above"
        for level in ("critical", "warning"):
            limit = rule[level]
            crossed = value > limit if above else value < limit
            if crossed:
                breaches.append(
                    {
                        "metric": metric,
                        "level": level,
                        "label": rule["label"],
                        "value": value,
                        "limit": limit,
                        "direction": rule["direction"],
                        "note": rule["note"],
                    }
                )
                # Only the worse of the two — "critical" already implies
                # "warning", and sending both says the same thing twice.
                break

    breaches.sort(key=lambda b: 0 if b["level"] == "critical" else 1)
    return breaches


def _due(breach: dict[str, Any], interval: float) -> bool:
    """Whether this crossing may be mailed about again yet."""
    key = f"{breach['metric']}:{breach['level']}"
    now = time.monotonic()
    last = _last_sent.get(key)
    if last is not None and now - last < interval:
        return False
    _last_sent[key] = now
    return True


async def check_once() -> list[dict[str, Any]]:
    """One pass. Returns the breaches it mailed about (possibly none)."""
    from app.notifications import resend_configured, send_email

    settings = get_settings()
    breaches = evaluate(collect_metrics())
    if not breaches:
        return []

    due = [b for b in breaches if _due(b, settings.alert_repeat_seconds)]
    if not due:
        return []

    if not settings.operator_email or not resend_configured():
        # Logged rather than silent: without this the only trace of a box in
        # trouble would be the absence of a mail nobody configured.
        logger.warning(
            "Progi przekroczone (%s), ale alerty nie sa skonfigurowane "
            "(ELDERMIND_OPERATOR_EMAIL / Resend)",
            ", ".join(f"{b['metric']}={b['value']}" for b in due),
        )
        return due

    subject, html, text = compose_alert(due)
    try:
        await send_email(settings.operator_email, subject, html, text)
        logger.info("Wyslano alert operatorski: %s", subject)
    except Exception as exc:  # noqa: BLE001 - an alert must not take the box down
        logger.warning("Nie udalo sie wyslac alertu: %s", exc)

    return due


def compose_alert(breaches: list[dict[str, Any]]) -> tuple[str, str, str]:
    worst = breaches[0]["level"]
    headline = "KRYTYCZNE" if worst == "critical" else "Ostrzezenie"
    subject = f"[Eldermind API] {headline}: {breaches[0]['label']}"

    rows = []
    lines = []
    for b in breaches:
        relation = "powyzej" if b["direction"] == "above" else "ponizej"
        rows.append(
            f'<tr><td style="padding:6px 12px 6px 0"><strong>{b["label"]}</strong></td>'
            f'<td style="padding:6px 12px 6px 0">{b["value"]}</td>'
            f'<td style="padding:6px 12px 6px 0">{relation} {b["limit"]}</td>'
            f'<td style="padding:6px 0;color:#6b625a">{b["note"]}</td></tr>'
        )
        lines.append(f"- {b['label']}: {b['value']} ({relation} {b['limit']}) — {b['note']}")

    html = (
        '<div style="font-family:system-ui,-apple-system,sans-serif;'
        'max-width:640px;line-height:1.6;color:#2b2622">'
        f'<h1 style="font-size:19px;margin:0 0 12px">{subject}</h1>'
        '<table style="border-collapse:collapse;font-size:14px">'
        + "".join(rows)
        + "</table>"
        '<p style="font-size:13px;color:#6b625a;margin-top:20px">'
        "Progi pochodza z <code>app/health.py</code> i sa te same, ktore rysuje "
        "konsola operatora. Ten sam prog nie przyjdzie czesciej niz raz na godzine."
        "</p></div>"
    )

    text = f"{subject}\n\n" + "\n".join(lines) + "\n"
    return subject, html, text


async def alert_loop() -> None:
    """Poll forever. Cancelled by the lifespan on shutdown."""
    interval = get_settings().alert_check_seconds
    logger.info("Monitoring wystartowal, sprawdzanie co %s s", interval)
    while True:
        try:
            await asyncio.sleep(interval)
            await check_once()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            # The loop must survive anything a single pass throws, or one bad
            # reading silently ends all future alerting.
            logger.warning("Blad w petli monitorujacej: %s", exc)
