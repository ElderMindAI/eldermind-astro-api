"""Usage notifications at 80% and 100% of the credit limit (§5.6).

**Why this service sends them and not the frontend.** Resend is wired up in
Next.js, and the obvious move was to flag the crossing here and let the panel
send. That fails on a detail: nothing in the frontend polls. The panel renders
when somebody opens it, and a warning that a customer is about to hit their
limit is worth exactly the notice it gives *before* they do. It is the same
reason the operator's alerts were pushed to phase 10 — except that this one has
a trigger already, because credits are counted here on every single call.

So the threshold is checked where the counter moves, and the mail goes out from
here. Resend is a plain REST API and `httpx` is already a dependency, so this
costs no new package on a service that lives on a narrow version ledge.

**Nothing here may break a request.** A notification is a courtesy; a chart is
what the customer paid for. Every failure below is logged and swallowed, and the
send runs as a background task so a slow mail provider cannot add latency to a
calculation on a one-vCPU box.

**Anti-spam is a flag, not a rate limiter.** `ApiKeyRecord.usage_alerts_sent`
records which thresholds have already been announced in the current period and
is cleared when the period rolls. Once per period per threshold, by
construction — not "probably not too often".
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

import httpx

from app.auth import USAGE_ALERT_THRESHOLDS, ApiKeyRecord, get_store
from app.config import get_settings
from app.subscriptions import get_subscription_store

logger = logging.getLogger(__name__)

_RESEND_ENDPOINT = "https://api.resend.com/emails"


def thresholds_crossed(record: ApiKeyRecord) -> list[int]:
    """Thresholds newly reached in this period, in ascending order.

    Returns a list rather than a single value because one large bundle call can
    take a key from 70% to over 100%, and the customer should get both the
    warning and the "you are out" message rather than silently losing the first.
    """
    percent = record.usage_ratio * 100
    return [
        threshold
        for threshold in USAGE_ALERT_THRESHOLDS
        if percent >= threshold and threshold not in record.usage_alerts_sent
    ]


def notify_usage_if_crossed(record: ApiKeyRecord) -> list[int]:
    """Mark the crossings and schedule the emails. Never raises.

    Marking happens synchronously and before the send: if the process dies
    between the two, the customer misses one notification. The other order —
    send first, mark after — turns the same crash into a mail every time the
    key is used until the flush lands, and an inbox full of "you have used 80%
    of your credits" is worse than one that is missing.
    """
    crossed = thresholds_crossed(record)
    if not crossed:
        return []

    record.usage_alerts_sent.extend(crossed)
    get_store().mark_dirty(record)

    if not _configured():
        logger.info(
            "Klucz %s przekroczyl %s%% zuzycia; Resend nieskonfigurowany, "
            "wiec nie wysylam maila",
            record.key_id,
            crossed,
        )
        return crossed

    for threshold in crossed:
        _schedule(_send_usage_alert(record, threshold))
    return crossed


def _configured() -> bool:
    settings = get_settings()
    return bool(settings.resend_api_key and settings.resend_from_email)


#: Public alias. `app.monitoring` sends the operator's alerts through the same
#: function rather than growing a second mailer — one place that knows how to
#: talk to Resend, one place to fix when a send starts failing.
resend_configured = _configured


async def send_email(to: str, subject: str, html: str, text: str) -> None:
    """POST one message to Resend. Raises on refusal; callers decide what that means.

    Split out of `_send_usage_alert` when the operator alerts arrived, because
    the alternative was a second copy of the same request with the same
    error-handling subtleties — including the one below, which took a while to
    learn: Resend puts the actual reason ("domain not verified", "from address
    not allowed") in the body, so raising on the status code alone leaves
    whoever reads the log with nothing to act on.
    """
    settings = get_settings()
    async with httpx.AsyncClient(timeout=10.0) as http:
        response = await http.post(
            _RESEND_ENDPOINT,
            headers={"Authorization": f"Bearer {settings.resend_api_key}"},
            json={
                "from": settings.resend_from_email,
                "to": [to],
                "subject": subject,
                "html": html,
                "text": text,
            },
        )
        if response.status_code >= 400:
            raise RuntimeError(
                f"Resend odrzucil wiadomosc ({response.status_code}): "
                f"{response.text[:500]}"
            )


def _schedule(coroutine) -> None:
    """Run a coroutine detached from the request, or drop it.

    `record_call` is called from synchronous code inside an async handler, so
    there is a loop to attach to in production. There is not one in a plain
    unit test, and a notification is not worth turning that into an error.
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        coroutine.close()
        return
    task = loop.create_task(coroutine)
    # Without a reference the loop may garbage-collect the task mid-flight.
    _pending.add(task)
    task.add_done_callback(_pending.discard)


_pending: set[asyncio.Task] = set()


async def _send_usage_alert(record: ApiKeyRecord, threshold: int) -> None:
    try:
        recipient = await _recipient_for(record)
        if not recipient:
            logger.warning(
                "Klucz %s przekroczyl %s%%, ale nie znam adresu e-mail konta %s",
                record.key_id,
                threshold,
                record.user_id,
            )
            return

        subject, html, text = _compose(record, threshold)
        await send_email(recipient, subject, html, text)

        logger.info(
            "Wyslano powiadomienie o %s%% zuzycia dla klucza %s", threshold, record.key_id
        )
    except Exception as exc:
        # Swallowed on purpose: see the module docstring. The threshold stays
        # marked, so this is one missed notification rather than a loop.
        logger.warning(
            "Nie udalo sie wyslac powiadomienia o %s%% dla klucza %s: %s",
            threshold,
            record.key_id,
            exc,
        )


async def _recipient_for(record: ApiKeyRecord) -> str | None:
    """The address to write to.

    Prefers what LemonSqueezy holds, because a paying customer gave that address
    for exactly this kind of message. Falls back to Supabase Auth, which is the
    only source for the free-tier keys — and those are precisely the accounts
    worth telling that they are running out.
    """
    if record.user_id:
        subscription = get_subscription_store().for_user(record.user_id)
        if subscription and subscription.email:
            return subscription.email
        return await _supabase_email(record.user_id)
    return None


async def _supabase_email(user_id: str) -> str | None:
    """Look up an account's email through the Supabase Auth admin API.

    Not PostgREST: `auth.users` is not in the `public` schema and is not exposed
    there. This is the one place this service reads anything about a person, and
    it reads exactly one field.
    """
    settings = get_settings()
    if not settings.supabase_url or not settings.supabase_service_role_key:
        return None

    url = f"{settings.supabase_url.rstrip('/')}/auth/v1/admin/users/{user_id}"
    key = settings.supabase_service_role_key
    try:
        async with httpx.AsyncClient(timeout=10.0) as http:
            response = await http.get(
                url, headers={"apikey": key, "Authorization": f"Bearer {key}"}
            )
            response.raise_for_status()
            return response.json().get("email")
    except Exception as exc:
        logger.warning("Nie udalo sie odczytac adresu konta %s: %s", user_id, exc)
        return None


#: Copy for both thresholds in both languages.
#:
#: Held here as data rather than in `messages/*.json` because those belong to
#: Next.js and this service cannot read them — and shipping the API a copy of a
#: file it does not own is how two versions of the same sentence start to
#: disagree. Four short strings are cheaper to keep honest than a build step.
#:
#: The two thresholds say different things on purpose. At 80% the useful action
#: is "decide now, before it stops". At 100% a request has already failed and
#: the only thing that helps is saying plainly when the allowance comes back.
_COPY: dict[str, dict[str, Any]] = {
    "pl": {
        "date_format": "%d.%m.%Y",
        "soon": "wkrótce",
        "footer": (
            "Eldermind Astro API · ten mail wysyłamy raz na okres rozliczeniowy "
            "dla każdego progu."
        ),
        80: {
            "subject": "Zużyłeś {threshold}% kredytów Eldermind API",
            "lead": (
                "Klucz <strong>{prefix}…</strong> zużył {used} z {limit} kredytów. "
                "Przy obecnym tempie limit skończy się przed {renews}, a wtedy "
                "wywołania zaczną wracać z błędem."
            ),
            "action": "Zobacz zużycie i plany",
        },
        100: {
            "subject": "Wyczerpałeś kredyty Eldermind API",
            "lead": (
                "Klucz <strong>{prefix}…</strong> zużył cały limit {limit} kredytów "
                "na ten okres. Kolejne wywołania będą odrzucane z błędem "
                "<code>INSUFFICIENT_CREDITS</code>, dopóki limit się nie odnowi — "
                "czyli do {renews}."
            ),
            "action": "Podnieś plan, żeby wrócić do pracy od razu",
        },
    },
    "en": {
        "date_format": "%d %b %Y",
        "soon": "soon",
        "footer": (
            "Eldermind Astro API · we send this once per billing period for each "
            "threshold."
        ),
        80: {
            "subject": "You have used {threshold}% of your Eldermind API credits",
            "lead": (
                "Key <strong>{prefix}…</strong> has used {used} of {limit} credits. "
                "At the current rate the allowance runs out before {renews}, and "
                "calls will start coming back as errors."
            ),
            "action": "See your usage and plans",
        },
        100: {
            "subject": "Your Eldermind API credits are used up",
            "lead": (
                "Key <strong>{prefix}…</strong> has used its entire allowance of "
                "{limit} credits for this period. Further calls will be refused "
                "with <code>INSUFFICIENT_CREDITS</code> until the allowance "
                "renews on {renews}."
            ),
            "action": "Upgrade to carry on right away",
        },
    },
}


def _compose(record: ApiKeyRecord, threshold: int) -> tuple[str, str, str]:
    """The message, in the language this key's owner reads."""
    settings = get_settings()
    language = _COPY.get(record.locale, _COPY["pl"])
    copy = language[100 if threshold >= 100 else 80]

    dashboard = _dashboard_url(settings.dashboard_url, record.locale)
    renews = (
        record.period_end.strftime(language["date_format"])
        if record.period_end
        else language["soon"]
    )
    # Non-breaking thin space as the thousands separator: a plain space wraps,
    # and "25\n000 credits" in a narrow email client reads as two numbers.
    used = f"{record.credits_used:,}".replace(",", " ")
    limit = f"{record.credits_limit:,}".replace(",", " ")

    subject = copy["subject"].format(threshold=threshold)
    lead = copy["lead"].format(
        prefix=record.key_prefix, used=used, limit=limit, renews=renews
    )
    action = copy["action"]

    html = (
        f'<div style="font-family:system-ui,-apple-system,sans-serif;'
        f'max-width:520px;line-height:1.6;color:#2b2622">'
        f'<h1 style="font-size:20px;margin:0 0 16px">{subject}</h1>'
        f"<p>{lead}</p>"
        f'<p style="margin:24px 0">'
        f'<a href="{dashboard}" style="background:#2b2622;color:#f6f1e7;'
        f'padding:12px 20px;border-radius:8px;text-decoration:none">{action}</a>'
        f"</p>"
        f'<p style="font-size:13px;color:#6b625a">{language["footer"]}</p>'
        f"</div>"
    )

    text = (
        f"{subject}\n\n"
        f"{_strip_tags(lead)}\n\n"
        f"{action}: {dashboard}\n"
    )

    return subject, html, text


def _dashboard_url(configured: str, locale: str) -> str:
    """Point the link at the customer's own language.

    The dashboard lives under `/[locale]/dashboard`, so sending an English
    reader to `/pl/dashboard` would answer "you have run out of credits" with a
    page in a language they did not choose.
    """
    for supported in ("pl", "en"):
        marker = f"/{supported}/"
        if marker in configured:
            return configured.replace(marker, f"/{locale}/", 1)
    return configured


def _strip_tags(markup: str) -> str:
    """The plain-text part of the same sentence, without a markup dependency."""
    return re.sub(r"<[^>]+>", "", markup)
