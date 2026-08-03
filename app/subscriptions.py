"""LemonSqueezy subscriptions: which variant is which plan, and who is paying (§5.6).

**Why this lives in the API and not in the Next.js webhook.** The rules attached
to a plan — how many credits, what rate limit, which systems — live in `PLANS`,
and this service is what enforces them. If the webhook decided that variant
123456 means `all_access`, the mapping would sit one process away from the table
it describes and the two would eventually disagree. So the webhook forwards the
variant id it was given and asks this service what it means.

**The mapping is configuration, not code.** `ELDERMIND_LEMONSQUEEZY_VARIANTS`
carries it, and an empty value disables the whole subscription module: no plan
can be applied, the console reports no revenue rather than zero, and everything
else keeps working. Same shape as `admin_api_key` — an unset secret closes the
door instead of opening it. That matters right now, because the store has not
passed LemonSqueezy's audit and no subscription product exists yet; when it
does, launching is a matter of pasting four ids into the environment.

**Idempotency is a requirement, not a nicety.** LemonSqueezy retries webhooks
and can deliver the same event more than once. One replayed
`subscription_payment_success` would zero a customer's credits in the middle of
their period, so every event carries a key and a key is only honoured once.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from app.auth import (
    PLANS,
    ApiKeyRecord,
    KeyStore,
    PersistentKeyStore,
    add_month,
    get_store,
    normalise_locale,
)
from app.config import get_settings
from app.storage import get_storage

logger = logging.getLogger(__name__)

#: Billing cycles we sell (§5.3: annual takes 20% off).
BILLING_CYCLES = ("monthly", "yearly")

#: Event names this service knows how to act on. Anything else is acknowledged
#: and ignored — LemonSqueezy sends more types than we subscribe to, and an
#: unknown one is not an error.
KNOWN_EVENTS = (
    "subscription_created",
    "subscription_updated",
    "subscription_cancelled",
    "subscription_expired",
    "subscription_payment_success",
    "subscription_payment_failed",
)

#: Statuses in which the customer still has the plan they paid for. `cancelled`
#: belongs here: LemonSqueezy marks a subscription cancelled the moment the
#: customer asks, but they keep the plan until `ends_at`. Downgrading then would
#: take away a period they have already paid for.
ENTITLED_STATUSES = frozenset({"on_trial", "active", "past_due", "cancelled"})

#: Grace after a failed payment for the plans that run someone else's production
#: (§5.6). It changes nothing on its own — LemonSqueezy owns the payment retry
#: schedule and tells us with `subscription_expired` when it has given up. This
#: is only how long the console should hold off before treating it as trouble.
GRACE_PERIOD_DAYS = 3

#: Plans that get the grace period. The rest wait for `subscription_expired`
#: like everyone else.
GRACE_PLANS = frozenset({"business", "enterprise"})


class VariantConfigError(ValueError):
    """The variant mapping in the environment does not parse, or names a plan
    that does not exist. Raised at read time so a typo surfaces as a loud
    failure on the first subscription call rather than as a customer silently
    landing on the free tier."""


@dataclass(frozen=True)
class PlanVariant:
    """One purchasable thing: a plan on a billing cycle, sold as a variant."""

    plan: str
    billing_cycle: str
    variant_id: str


def parse_variants(
    raw: str, plans: dict[str, dict[str, Any]] | None = None
) -> dict[str, PlanVariant]:
    """Parse `plan:cycle=variant_id, ...` into a variant-keyed map.

    Keyed by variant id because that is the direction the webhook needs: an
    event arrives naming a variant and we have to say what plan it is. The
    checkout needs the other direction and gets it from `variant_for`, which is
    a scan over at most a handful of entries.

    Raises:
        VariantConfigError: on a malformed entry, an unknown billing cycle, a
            plan that is not in `PLANS`, a plan that entitles nothing, or a
            variant id used twice. Every one of those is a configuration
            mistake that would otherwise show up as a paying customer on the
            wrong plan — or, in the entitlement case, as a paying customer
            getting 403 on every endpoint.
    """
    plans = PLANS if plans is None else plans
    variants: dict[str, PlanVariant] = {}

    for entry in (part.strip() for part in raw.split(",")):
        if not entry:
            continue

        left, separator, variant_id = entry.partition("=")
        plan, cycle_separator, billing_cycle = left.strip().partition(":")
        plan, billing_cycle, variant_id = (
            plan.strip(),
            billing_cycle.strip(),
            variant_id.strip(),
        )

        if not separator or not cycle_separator or not plan or not variant_id:
            raise VariantConfigError(
                f"Nie umiem odczytac wpisu {entry!r}. Oczekiwany format: "
                "'plan:cykl=id_wariantu', np. 'all_access:monthly=123456'."
            )
        if billing_cycle not in BILLING_CYCLES:
            raise VariantConfigError(
                f"Nieznany cykl rozliczeniowy {billing_cycle!r} we wpisie {entry!r}. "
                f"Dozwolone: {', '.join(BILLING_CYCLES)}."
            )
        if plan not in plans:
            raise VariantConfigError(
                f"Wariant {variant_id} wskazuje na plan {plan!r}, ktorego nie ma "
                f"w PLANS. Dostepne plany: {', '.join(sorted(plans))}."
            )
        if not plans[plan]["entitlements"] and not plans[plan].get("included_systems"):
            # The guard still stands, only its reason narrowed. A plan with no
            # entitlements answers 403 on every call — unless it sells a choice,
            # in which case the key starts empty on purpose and the customer
            # fills it from the dashboard. `starter` used to fail here for the
            # second reason; now it passes, and only a genuinely empty plan is
            # caught.
            raise VariantConfigError(
                f"Plan {plan!r} nie ma ani uprawnien w PLANS, ani systemow do "
                "wyboru, wiec klient, ktory go kupi, dostanie 403 na kazdym "
                "endpoincie. Nie sprzedawaj go w tym stanie."
            )
        if variant_id in variants:
            raise VariantConfigError(
                f"Wariant {variant_id} jest przypisany dwa razy. Jeden wariant "
                "LemonSqueezy to dokladnie jeden plan i jeden cykl."
            )

        variants[variant_id] = PlanVariant(plan, billing_cycle, variant_id)

    return variants


def configured_variants() -> dict[str, PlanVariant]:
    """The mapping from the environment. Empty means the module is off."""
    return parse_variants(get_settings().lemonsqueezy_variants)


def subscriptions_enabled() -> bool:
    """True once at least one variant is configured.

    Every subscription surface asks this first, so that an unconfigured
    deployment says "subscriptions are not available yet" rather than failing in
    a way somebody has to debug.
    """
    return bool(get_settings().lemonsqueezy_variants.strip())


def plan_for_variant(variant_id: str) -> PlanVariant | None:
    return configured_variants().get(str(variant_id))


def variant_for(plan: str, billing_cycle: str) -> PlanVariant | None:
    """The variant to open a checkout against. Used by the dashboard."""
    return next(
        (
            variant
            for variant in configured_variants().values()
            if variant.plan == plan and variant.billing_cycle == billing_cycle
        ),
        None,
    )


@dataclass
class SubscriptionRecord:
    """One LemonSqueezy subscription, as far as this service cares.

    Deliberately not a mirror of their object: we keep the identifiers needed to
    act (subscription, customer, variant), the money needed for the revenue
    tile, and the dates the customer sees. Everything else stays theirs.
    """

    subscription_id: str
    plan: str
    billing_cycle: str
    status: str
    user_id: str | None = None
    #: The key this subscription pays for. Null only in the window between a
    #: payment arriving and a key being minted for the account.
    key_id: str | None = None
    variant_id: str | None = None
    customer_id: str | None = None
    #: The address LemonSqueezy has. Not necessarily the Supabase login (§3 of
    #: the phase brief), which is why matching by it is a fallback, not a rule.
    email: str | None = None
    currency: str | None = None
    amount_cents: int | None = None
    renews_at: datetime | None = None
    #: When a cancelled subscription stops entitling. Until then the customer
    #: keeps what they paid for.
    ends_at: datetime | None = None
    grace_until: datetime | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    @property
    def entitles(self) -> bool:
        return self.status in ENTITLED_STATUSES


@dataclass
class SubscriptionEvent:
    """A webhook delivery we have already acted on.

    `event_key` is a fingerprint of the raw request body computed by the
    webhook. LemonSqueezy has no delivery id we can rely on, but a retry is
    byte-identical to the original and two genuinely different events never are
    — they differ at least in `updated_at`. The money fields are copied out
    because this table, not the subscription rows, is what "revenue this month"
    is summed from: a subscription shows the current price, a payment is a thing
    that happened once.
    """

    event_key: str
    event_name: str
    subscription_id: str | None = None
    amount_cents: int | None = None
    currency: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


class SubscriptionStore:
    """Subscriptions and the events that produced them.

    **Every write goes straight through to the database**, unlike credit
    counters, which are buffered. There is no volume argument for buffering here
    — a busy month is a few hundred events — and the failure mode is the wrong
    one: a lost `subscription_payment_success` means a customer who paid is
    sitting on the free tier, which they will notice before we do.

    Without Supabase configured this is a plain in-memory store, exactly like
    `KeyStore`, so the tests and local development need no database.
    """

    def __init__(self) -> None:
        self._by_id: dict[str, SubscriptionRecord] = {}
        self._events: dict[str, SubscriptionEvent] = {}

    # --- Loading --------------------------------------------------------

    async def load(self) -> int:
        """Pull subscriptions and recent events into memory, once, at startup."""
        storage = get_storage()
        if storage is None:
            return 0

        for row in await storage.select("subscriptions", {"select": "*"}):
            record = _record_from_row(row)
            self._by_id[record.subscription_id] = record

        # Only the current month is needed in memory: the revenue tile reads
        # month-to-date, and the dedupe window that matters is however long
        # LemonSqueezy keeps retrying — hours, not months.
        for row in await storage.select(
            "subscription_events",
            {"select": "*", "order": "created_at.desc", "limit": "5000"},
        ):
            event = _event_from_row(row)
            self._events[event.event_key] = event

        return len(self._by_id)

    # --- Reads ----------------------------------------------------------

    def get(self, subscription_id: str) -> SubscriptionRecord | None:
        return self._by_id.get(subscription_id)

    def all(self) -> list[SubscriptionRecord]:
        """Every subscription, newest first — the operator's list."""
        return sorted(
            self._by_id.values(), key=lambda r: r.created_at, reverse=True
        )

    def for_user(self, user_id: str) -> SubscriptionRecord | None:
        """The account's live subscription, if it has one.

        An account can accumulate rows over time (cancelled, then resubscribed),
        so an entitling row wins over an expired one regardless of age.
        """
        owned = [r for r in self._by_id.values() if r.user_id == user_id]
        if not owned:
            return None
        return sorted(
            owned, key=lambda r: (r.entitles, r.updated_at), reverse=True
        )[0]

    def find_by_email(self, email: str) -> SubscriptionRecord | None:
        target = email.strip().lower()
        return next(
            (
                r
                for r in self._by_id.values()
                if r.email and r.email.strip().lower() == target
            ),
            None,
        )

    def seen(self, event_key: str) -> bool:
        return event_key in self._events

    def events(self) -> list[SubscriptionEvent]:
        return sorted(self._events.values(), key=lambda e: e.created_at, reverse=True)

    def revenue_since(self, since: datetime) -> dict[str, Any] | None:
        """Money actually charged since `since`, or None when there is nothing
        to report.

        None and zero are different statements and the console draws them
        differently (§13, phase 8): None means "no subscription has ever
        existed", zero means "a month with no charges", which is a fact worth
        showing. Currency comes from the events rather than from configuration
        because it is what the customer was really billed in.
        """
        if not self._by_id and not self._events:
            return None

        charges = [
            e
            for e in self._events.values()
            if e.event_name == "subscription_payment_success"
            and e.created_at >= since
            and e.amount_cents is not None
        ]
        currencies = {e.currency for e in charges if e.currency}
        if len(currencies) > 1:
            # One store, one base currency (§5.6) — if this ever fires, the tile
            # is summing apples and oranges and somebody needs to know.
            logger.warning(
                "Przychod liczony z wielu walut naraz: %s", sorted(currencies)
            )
        return {
            "amount_cents": sum(e.amount_cents or 0 for e in charges),
            "currency": next(iter(currencies)) if len(currencies) == 1 else None,
            "payments": len(charges),
        }

    # --- Writes ---------------------------------------------------------

    async def remember_event(self, event: SubscriptionEvent) -> bool:
        """Record an event, or report that it has already been handled.

        Returns False for a replay. The caller must then do nothing at all —
        that is the whole point, and the reason this is checked before any plan
        is touched rather than after.
        """
        if event.event_key in self._events:
            return False
        self._events[event.event_key] = event

        storage = get_storage()
        if storage is not None:
            try:
                await storage.insert("subscription_events", [_event_row(event)])
            except Exception:
                # Do not keep a memory-only record of an event we failed to
                # write: a restart would then let the same delivery through
                # twice, which is exactly what this table prevents.
                self._events.pop(event.event_key, None)
                raise
        return True

    async def forget_event(self, event_key: str) -> None:
        """Release a claimed event so LemonSqueezy's retry can be honoured.

        The claim is taken *before* the plan is touched, so a replay cannot slip
        through while the first delivery is still being processed. If that
        processing then fails, holding the claim would turn a transient error
        into a payment that never applies — so the claim is dropped and the
        retry gets a fair go.
        """
        self._events.pop(event_key, None)
        storage = get_storage()
        if storage is not None:
            try:
                await storage.delete(
                    "subscription_events", {"event_key": f"eq.{event_key}"}
                )
            except Exception as exc:  # pragma: no cover - network failure path
                logger.error(
                    "Nie udalo sie zwolnic zdarzenia %s; ponowienie zostanie "
                    "odrzucone jako duplikat: %s",
                    event_key,
                    exc,
                )

    async def save(self, record: SubscriptionRecord) -> None:
        """Insert or update, written before the caller is told it worked."""
        record.updated_at = datetime.now(timezone.utc)
        self._by_id[record.subscription_id] = record

        storage = get_storage()
        if storage is not None:
            await storage.insert("subscriptions", [_row_for(record)], upsert=True)


#: Events after which the customer starts a fresh allowance. Deliberately not
#: `subscription_updated`: LemonSqueezy sends that for plenty of changes that
#: are not a payment, and resetting on it would let anyone top themselves up by
#: editing their billing address.
_RESET_EVENTS = frozenset({"subscription_created", "subscription_payment_success"})


async def apply_subscription_event(
    *,
    event_key: str,
    event_name: str,
    subscription_id: str,
    variant_id: str | None = None,
    user_id: str | None = None,
    email: str | None = None,
    status: str | None = None,
    customer_id: str | None = None,
    renews_at: datetime | None = None,
    ends_at: datetime | None = None,
    amount_cents: int | None = None,
    currency: str | None = None,
    locale: str | None = None,
) -> dict[str, Any]:
    """Turn one webhook delivery into the plan on somebody's API key.

    This is the whole of Faza 9's business logic and it lives here rather than
    in the route so that the route stays a thin adapter and this stays testable
    without HTTP. The rules, in the order they are applied:

    - **A replay does nothing.** The event is claimed first; if the claim fails,
      we already handled this delivery and return without touching anything.
    - **Cancelling is not expiry.** A cancelled subscription keeps its plan
      until `ends_at`; the customer paid for that period. Only
      `subscription_expired` downgrades.
    - **A downgrade is to `free`, never a revocation.** Someone who stopped
      paying is not a security incident. Their integration keeps working on the
      free allowance and can invite them back on its own.
    - **A failed payment changes nothing immediately.** LemonSqueezy owns the
      retry schedule and tells us with `subscription_expired` when it has given
      up. Business and Enterprise additionally get a recorded grace window so
      the console can show it, per §5.6.
    - **No key means mint one.** A customer who has just paid should find a
      working key, not an instruction.
    """
    store = get_subscription_store()

    if not subscriptions_enabled():
        # Not an error: this is the configured state until the store passes
        # audit. The webhook logs it and acknowledges, so LemonSqueezy stops
        # retrying something we have deliberately switched off.
        return {"applied": False, "reason": "subscriptions_disabled"}

    if event_name not in KNOWN_EVENTS:
        return {"applied": False, "reason": "ignored_event", "event": event_name}

    claimed = await store.remember_event(
        SubscriptionEvent(
            event_key=event_key,
            event_name=event_name,
            subscription_id=subscription_id,
            amount_cents=amount_cents if event_name == "subscription_payment_success" else None,
            currency=currency if event_name == "subscription_payment_success" else None,
        )
    )
    if not claimed:
        return {"applied": False, "reason": "duplicate", "subscription_id": subscription_id}

    try:
        return await _apply(
            store=store,
            event_name=event_name,
            subscription_id=subscription_id,
            variant_id=variant_id,
            user_id=user_id,
            email=email,
            status=status,
            customer_id=customer_id,
            renews_at=renews_at,
            ends_at=ends_at,
            amount_cents=amount_cents,
            currency=currency,
            locale=locale,
        )
    except Exception:
        await store.forget_event(event_key)
        raise


async def _apply(
    *,
    store: SubscriptionStore,
    event_name: str,
    subscription_id: str,
    variant_id: str | None,
    user_id: str | None,
    email: str | None,
    status: str | None,
    customer_id: str | None,
    renews_at: datetime | None,
    ends_at: datetime | None,
    amount_cents: int | None,
    currency: str | None,
    locale: str | None,
) -> dict[str, Any]:
    existing = store.get(subscription_id)

    variant = plan_for_variant(variant_id) if variant_id else None
    if variant is None and existing is None:
        # A subscription we have never seen, for a product we do not sell. Do
        # not guess a plan from it — record nothing and say so loudly, because
        # the alternative is a customer on a plan nobody chose.
        logger.warning(
            "Zdarzenie %s dotyczy wariantu %s, ktorego nie ma w konfiguracji "
            "(subskrypcja %s). Nic nie zmieniam.",
            event_name,
            variant_id,
            subscription_id,
        )
        return {"applied": False, "reason": "unknown_variant", "variant_id": variant_id}

    plan = variant.plan if variant else existing.plan  # type: ignore[union-attr]
    billing_cycle = (
        variant.billing_cycle if variant else existing.billing_cycle  # type: ignore[union-attr]
    )

    record = existing or SubscriptionRecord(
        subscription_id=subscription_id,
        plan=plan,
        billing_cycle=billing_cycle,
        status=status or "active",
    )
    record.plan = plan
    record.billing_cycle = billing_cycle
    record.status = status or _status_from_event(event_name, record.status)
    record.variant_id = variant_id or record.variant_id
    record.customer_id = customer_id or record.customer_id
    record.email = email or record.email
    record.renews_at = renews_at or record.renews_at
    record.ends_at = ends_at if ends_at is not None else record.ends_at
    if amount_cents is not None:
        record.amount_cents = amount_cents
    if currency:
        record.currency = currency

    # An account carried on the first event covers every later one: LemonSqueezy
    # only sends `custom_data` on the checkout that created the subscription, so
    # renewals arrive without it.
    record.user_id = user_id or record.user_id

    if event_name == "subscription_payment_failed":
        record.grace_until = (
            datetime.now(timezone.utc) + timedelta(days=GRACE_PERIOD_DAYS)
            if plan in GRACE_PLANS
            else None
        )
    elif event_name == "subscription_payment_success":
        record.grace_until = None

    # What the key should end up on. `expired` is the only event that takes a
    # plan away; everything else either keeps it or is a status LemonSqueezy has
    # already declared non-entitling (`unpaid`, `paused`).
    if event_name == "subscription_expired" or not record.entitles:
        target_plan = "free"
    else:
        target_plan = plan

    key_store = get_store()
    key = _key_for(key_store, record)
    if key is None and record.user_id and target_plan != "free":
        key = await _mint_key_for(key_store, record.user_id, locale)
    if key is not None:
        record.key_id = key.key_id
        # The checkout carries the language the customer was reading the
        # dashboard in when they paid. Trusted over whatever the key was minted
        # with, because it is the more recent statement of the same preference.
        if locale:
            resolved = normalise_locale(locale)
            if key.locale != resolved:
                key.locale = resolved
                key_store.mark_dirty(key)

    await store.save(record)

    if key is None:
        # Reached only when there is genuinely no account to attach this to —
        # no `user_id` in the checkout and no earlier event that carried one.
        # A failure to *create* a key does not land here: it raises, so the
        # webhook returns 500 and LemonSqueezy retries (see `_mint_key_for`).
        logger.warning(
            "Subskrypcja %s (%s, plan %s) nie ma konta ani klucza, do ktorego "
            "moglbym ja przypisac. Wiersz zapisany, plan NIE zmieniony.",
            subscription_id,
            event_name,
            plan,
        )
        return {
            "applied": False,
            "reason": "unmatched_account",
            "subscription_id": subscription_id,
            "plan": plan,
        }

    changed = await _apply_plan_to_key(
        key_store,
        key,
        target_plan,
        reset_credits=event_name in _RESET_EVENTS and target_plan != "free",
    )

    logger.info(
        "Subskrypcja %s: %s -> plan %s na kluczu %s (%s)",
        subscription_id,
        event_name,
        target_plan,
        key.key_id,
        changed or "bez zmian",
    )

    return {
        "applied": True,
        "subscription_id": subscription_id,
        "key_id": key.key_id,
        "plan": target_plan,
        "billing_cycle": billing_cycle,
        "status": record.status,
        "changed": changed,
    }


def _status_from_event(event_name: str, current: str) -> str:
    """Fall back to the event name when LemonSqueezy sends no status.

    Their payloads normally carry one; this keeps a malformed or partial
    delivery from parking a subscription in whatever it happened to be before.
    """
    return {
        "subscription_created": "active",
        "subscription_payment_success": "active",
        "subscription_cancelled": "cancelled",
        "subscription_expired": "expired",
        "subscription_payment_failed": "past_due",
    }.get(event_name, current)


def _key_for(store: KeyStore, record: SubscriptionRecord) -> ApiKeyRecord | None:
    """The key this subscription pays for, preferring the one already linked."""
    if record.key_id:
        linked = store.get_by_id(record.key_id)
        if linked is not None and linked.revoked_at is None:
            return linked
    if record.user_id:
        return store.for_user_id(record.user_id)
    return None


async def _mint_key_for(
    store: KeyStore, user_id: str, locale: str | None = None
) -> ApiKeyRecord | None:
    """Give a paying customer a key if they have not made one yet.

    The plaintext is discarded here on purpose: it is shown exactly once, on the
    screen that mints it, and this is not that screen. The customer sees the key
    in their dashboard the same way they would have if they had clicked the
    button — the point is only that the plan has something to attach to.

    **Failures propagate.** This swallowed them once, and the live run showed
    what that costs: a database rejecting the insert came back to the webhook as
    `unmatched_account` — a claim that we did not know whose payment this was,
    when the account had matched perfectly — with HTTP 200 attached, so
    LemonSqueezy never retried. A customer who paid would have been left on the
    free tier, and the log would have pointed at the wrong problem. Raising
    instead releases the event claim upstream and lets the retry do its job.
    """
    language = normalise_locale(locale)
    if not isinstance(store, PersistentKeyStore):
        _, record = store.create(
            name="subscription", plan="free", user_id=user_id, locale=language
        )
        return record
    _, record = await store.create_persistent(
        name="subscription", plan="free", user_id=user_id, locale=language
    )
    return record


async def _apply_plan_to_key(
    store: KeyStore,
    key: ApiKeyRecord,
    plan: str,
    *,
    reset_credits: bool,
) -> dict[str, Any]:
    """Put a plan's numbers on a key, and start a fresh period if it was paid for.

    A plan is its numbers — carrying old limits across would leave the word
    "business" attached to free-tier quotas, the same reasoning as the operator's
    manual plan change in `admin.py`.

    Credits do not roll over (§5.6): a renewal is a new allowance, not an
    addition to the old one.
    """
    settings = PLANS[plan]
    changes: dict[str, Any] = {}

    if key.plan != plan:
        key.plan = plan
        key.credits_limit = settings["credits"]
        key.rate_limit_rpm = settings["rate_limit_rpm"]
        key.entitlements = list(settings["entitlements"])
        changes.update(
            plan=plan,
            credits_limit=key.credits_limit,
            rate_limit_rpm=key.rate_limit_rpm,
            entitlements=key.entitlements,
        )

    if reset_credits:
        now = datetime.now(timezone.utc)
        key.credits_used = 0
        key.period_start = now
        key.period_end = add_month(now)
        key.usage_alerts_sent = []
        changes.update(
            credits_used=0,
            period_start=now.isoformat(),
            period_end=key.period_end.isoformat(),
        )

    if changes and isinstance(store, PersistentKeyStore):
        # Written now rather than at the next flush: this is money-adjacent and
        # rare, and one lost to a restart resurfaces as a billing complaint
        # nobody can reconstruct.
        await store.persist_fields(key.key_id, changes)

    return changes


def _row_for(record: SubscriptionRecord) -> dict[str, Any]:
    return {
        "subscription_id": record.subscription_id,
        "user_id": record.user_id,
        "key_id": record.key_id,
        "plan": record.plan,
        "billing_cycle": record.billing_cycle,
        "status": record.status,
        "variant_id": record.variant_id,
        "customer_id": record.customer_id,
        "email": record.email,
        "currency": record.currency,
        "amount_cents": record.amount_cents,
        "renews_at": _iso(record.renews_at),
        "ends_at": _iso(record.ends_at),
        "grace_until": _iso(record.grace_until),
        "created_at": record.created_at.isoformat(),
        "updated_at": record.updated_at.isoformat(),
    }


def _record_from_row(row: dict[str, Any]) -> SubscriptionRecord:
    now = datetime.now(timezone.utc)
    return SubscriptionRecord(
        subscription_id=str(row["subscription_id"]),
        plan=row["plan"],
        billing_cycle=row["billing_cycle"],
        status=row["status"],
        user_id=row.get("user_id"),
        key_id=row.get("key_id"),
        variant_id=row.get("variant_id"),
        customer_id=row.get("customer_id"),
        email=row.get("email"),
        currency=row.get("currency"),
        amount_cents=row.get("amount_cents"),
        renews_at=parse_timestamp(row.get("renews_at")),
        ends_at=parse_timestamp(row.get("ends_at")),
        grace_until=parse_timestamp(row.get("grace_until")),
        created_at=parse_timestamp(row.get("created_at")) or now,
        updated_at=parse_timestamp(row.get("updated_at")) or now,
    )


def _event_row(event: SubscriptionEvent) -> dict[str, Any]:
    return {
        "event_key": event.event_key,
        "event_name": event.event_name,
        "subscription_id": event.subscription_id,
        "amount_cents": event.amount_cents,
        "currency": event.currency,
        "created_at": event.created_at.isoformat(),
    }


def _event_from_row(row: dict[str, Any]) -> SubscriptionEvent:
    return SubscriptionEvent(
        event_key=row["event_key"],
        event_name=row["event_name"],
        subscription_id=(
            str(row["subscription_id"]) if row.get("subscription_id") else None
        ),
        amount_cents=row.get("amount_cents"),
        currency=row.get("currency"),
        created_at=parse_timestamp(row.get("created_at"))
        or datetime.now(timezone.utc),
    )


def parse_timestamp(value: Any) -> datetime | None:
    """Parse a timestamp from PostgREST or from a LemonSqueezy payload.

    LemonSqueezy sends `2026-08-03T12:00:00.000000Z`; PostgREST sends
    `+00:00`. Anything that arrives without a zone is read as UTC, because a
    naive datetime compared against an aware one raises at the worst moment —
    inside a webhook that is already being retried.
    """
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        moment = value
    else:
        try:
            moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            logger.warning("Nie umiem odczytac znacznika czasu %r", value)
            return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _iso(moment: datetime | None) -> str | None:
    return moment.isoformat() if moment else None


_store: SubscriptionStore | None = None


def get_subscription_store() -> SubscriptionStore:
    global _store
    if _store is None:
        _store = SubscriptionStore()
    return _store


def reset_subscription_store() -> None:
    """Drop the singleton. For tests."""
    global _store
    _store = None
