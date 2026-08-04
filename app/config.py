"""Service configuration, read from the environment.

Nothing here has a production-safe default that could be wrong silently: the
service starts in a permissive local mode unless `ELDERMIND_ENV=production`, and
production mode refuses to start without the secrets it needs.
"""

from __future__ import annotations

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env.local", env_prefix="ELDERMIND_", extra="ignore"
    )

    env: str = Field(default="development", description="development | production")

    # --- Public identity ---
    base_url: str = "http://127.0.0.1:8010"
    docs_url: str = "https://eldermind.io/api/docs"

    #: Host headers the MCP transport will accept, comma-separated. The SDK
    #: rejects anything else with 421 as DNS-rebinding protection — correct, but
    #: it means the public hostname MUST be listed here or every MCP request
    #: fails once the service sits behind nginx.
    mcp_allowed_hosts: str = "127.0.0.1:8010,localhost:8010,api.eldermind.io"

    @property
    def allowed_hosts(self) -> list[str]:
        hosts = [h.strip() for h in self.mcp_allowed_hosts.split(",") if h.strip()]
        if not self.is_production:
            # Starlette's TestClient sends Host: testserver.
            hosts += ["testserver", "127.0.0.1", "localhost"]
        return hosts

    # --- Concurrency (§2.5: the VPS has ONE vCPU) ---
    #: Hard ceiling on simultaneous CPU-bound calculations. Not an optimisation:
    #: without it, three concurrent transit requests stall the frontend, the
    #: report worker and the unrelated services sharing this box.
    max_concurrent_calculations: int = 2
    #: How long a request waits for a calculation slot before giving up. Better
    #: a fast 503 with Retry-After than a connection held open for a minute.
    calculation_queue_timeout_seconds: float = 20.0

    # --- Storage ---
    redis_url: str = "redis://127.0.0.1:6379/3"
    #: Job queue for transit scans. A **different database** from the cache on
    #: purpose: flushing the cache to force a recompute must not also throw away
    #: queued work, and the report backend's own RQ lives in db 0.
    jobs_redis_url: str = "redis://127.0.0.1:6379/4"
    #: How long a synchronous caller (the MCP tool, and any client that asked
    #: for `wait=true`) waits for a queued scan before giving up on waiting.
    #: The job keeps running; only the waiting stops.
    transit_wait_timeout_seconds: float = 120.0
    #: When false the service runs fully in-process: an in-memory cache and a
    #: static development key. Lets the whole API be tested without Redis.
    use_redis: bool = False

    #: Durable home for keys, usage metrics and OAuth registrations. Empty means
    #: memory-only — fine for tests and local work, fatal in production, where
    #: every `pm2 restart` would otherwise revoke every customer's key.
    supabase_url: str = ""
    supabase_service_role_key: str = ""

    #: How long a credit charge or usage event may sit in memory before being
    #: written. Credits are counted in memory and flushed behind the request
    #: because a database round-trip in the hot path costs more than the whole
    #: calculation does (§2.5). The trade: a hard crash loses at most this many
    #: seconds of charges, always in the customer's favour.
    write_flush_interval_seconds: float = 5.0

    # --- Cache TTLs (§2.4) ---
    #: Time-invariant systems (Human Design, Gene Keys, BaZi, Matrix, natal).
    cache_ttl_static_seconds: int = 60 * 60 * 24 * 30
    #: Systems that move with the reference date — expire at midnight UTC.
    cache_ttl_dated_seconds: int = 60 * 60 * 24

    #: Resend, for the 80% and 100% usage emails (§5.6). Both empty means the
    #: thresholds are still tracked — so nobody gets a burst of backdated mail
    #: when they are filled in — but nothing is sent.
    resend_api_key: str = ""
    resend_from_email: str = ""
    #: Where those emails send the customer. Their dashboard, not the pricing
    #: page: someone who has just run out needs to see their own numbers first.
    dashboard_url: str = "https://eldermind.io/pl/dashboard"

    #: Who gets the operator alerts (§5c). Empty disables sending — the loop
    #: still runs and still logs, which is what makes a missing address visible
    #: instead of silent.
    operator_email: str = ""
    #: How often the box is checked. Five minutes: a load spike that matters
    #: lasts longer than that, and a shorter period would mostly measure the
    #: cost of measuring on a one-vCPU machine.
    alert_check_seconds: float = 300.0
    #: Minimum gap between two mails about the *same* threshold. A machine under
    #: load crosses the same line on every pass, and sixty identical messages is
    #: an inbox nobody reads — which is the same as having no alerting.
    alert_repeat_seconds: float = 3600.0

    #: LemonSqueezy variant -> plan mapping (§5.6), as
    #: `plan:cycle=variant_id, ...` — for example
    #: `all_access:monthly=123456,all_access:yearly=123457`.
    #:
    #: Empty disables the subscription module: no plan can be bought or applied,
    #: the console reports no revenue instead of zero, and the rest of the
    #: service is unaffected. Deny by default, same as `admin_api_key` — and the
    #: reason Faza 9 could be built and tested before the store passed
    #: LemonSqueezy's audit. Launching means pasting ids in here, nothing else.
    lemonsqueezy_variants: str = ""

    #: Credential for `/admin/*`, held only by the Next.js server. Separate from
    #: any `sk_live_` key on purpose: a customer key must never be able to mint
    #: or revoke other customers' keys, however wide its plan. Empty means the
    #: admin router refuses everything — deny by default.
    admin_api_key: str = ""

    #: Server-side secret mixed into every stored key hash (`app.auth.hash_key`).
    #:
    #: This is what makes the database alone insufficient to forge a key. The
    #: row already carries `key_lookup`, a plain SHA-256 of the key, because
    #: something has to index it; anyone who can *write* to `api_keys` could
    #: therefore insert a row with a lookup and a hash of their own choosing and
    #: hand themselves a Business-plan key. They cannot compute a valid HMAC
    #: without this value.
    #:
    #: **Permanent, not rotatable.** The plaintext keys are never stored, so an
    #: existing hash can never be recomputed under a new pepper. Changing or
    #: losing this value invalidates every customer key in existence and the
    #: only recovery is re-minting them by hand. Back it up wherever the
    #: Supabase service-role key is backed up, and treat it with the same care.
    key_pepper: str = ""

    # --- Development convenience ---
    #: Accepted as a bearer token when env != production. Never used in
    #: production: `Settings.validate_production()` rejects it outright.
    dev_api_key: str = "sk_test_development"

    def validate_production(self) -> None:
        """Fail loudly at startup rather than quietly serving an open API."""
        if self.env != "production":
            return
        problems = []
        if not self.use_redis:
            problems.append(
                "ELDERMIND_USE_REDIS must be true in production "
                "(quota and rate limiting need shared state)"
            )
        if self.base_url.startswith("http://"):
            problems.append("ELDERMIND_BASE_URL must be https in production")
        if not self.supabase_url or not self.supabase_service_role_key:
            problems.append(
                "ELDERMIND_SUPABASE_URL and ELDERMIND_SUPABASE_SERVICE_ROLE_KEY "
                "must be set in production (without them every restart silently "
                "invalidates every customer's API key)"
            )
        # Refusing to start beats starting with an empty pepper: an empty one
        # still produces valid-looking hashes, so the mistake would surface
        # months later as "the database leaked and the keys were forgeable"
        # rather than immediately as a failed deploy.
        if len(self.key_pepper) < 32:
            problems.append(
                "ELDERMIND_KEY_PEPPER must be set in production and at least 32 "
                "characters (it is what stops a database write from forging a "
                "working API key). Generate with: "
                "python -c \"import secrets; print(secrets.token_urlsafe(32))\""
            )
        if problems:
            raise RuntimeError("Refusing to start: " + "; ".join(problems))

    @property
    def is_production(self) -> bool:
        return self.env == "production"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
