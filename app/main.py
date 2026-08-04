"""Eldermind Astro API — application entry point.

One process, two interfaces over one engine: REST under `/v1/*` and (from
phase 5) MCP under `/mcp`. Both call `app.service`, so there is exactly one
implementation of caching, concurrency limiting and error handling.
"""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from eldermind_core import ENGINE_VERSION

from app.auth import PersistentKeyStore, get_store
from app.cache import get_cache
from app.config import get_settings
from app.dependencies import new_request_id
from app.errors import register_error_handlers
from app.oauth import get_provider
from app.oauth_routes import register_oauth
from app.routers import admin, oauth_consent, systems, tools
from app.schemas import HealthResponse
from app.storage import close_storage
from app.subscriptions import get_subscription_store

logger = logging.getLogger(__name__)

DESCRIPTION = """
Eight esoteric systems, one deterministic API, ready for AI agents.

Human Design, Gene Keys, BaZi, Jyotish, the Matrix of Destiny, numerology, the
draconic chart and Western astrology — computed locally on the Swiss Ephemeris,
with no third-party API in the path.

**Deterministic by construction.** Pin `reference_date` and the same input
returns the same bytes forever. That is what makes responses cacheable, testable
and safe to put in an SLA — 23 golden fixtures fail the build if any number moves.

**Detail levels.** A full profile is ~30 KB, roughly 7 700 tokens. Ask for
`detail: "summary"` and it becomes ~2 KB of conclusions instead — the difference
between a tool result a model can work with and one that fills its context.

**Partial success.** In the bundle, one failing system does not cost you the
other seven; failures are reported in `meta.errors[]`.
"""


async def _flush_writes_forever(store: PersistentKeyStore, interval: float) -> None:
    """Drain buffered credit charges and usage events on a timer.

    Runs for the life of the process. Failures are swallowed on purpose: a
    database hiccup must not take down an API whose actual job — computing
    charts — needs nothing from that database. The buffer simply carries over
    to the next tick.
    """
    while True:
        await asyncio.sleep(interval)
        try:
            await store.flush()
        except Exception as exc:  # pragma: no cover - network failure path
            logger.warning("Nie udalo sie zrzucic zuzycia do bazy: %s", exc)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    settings.validate_production()
    get_cache()

    # Keys live in memory for the whole process, so verification stays a hash
    # lookup. This is the one moment they are read from the database.
    store = get_store()
    flusher: asyncio.Task | None = None
    if isinstance(store, PersistentKeyStore):
        loaded = await store.load()
        logger.info("Wczytano %d kluczy API z bazy", loaded)
        flusher = asyncio.create_task(
            _flush_writes_forever(store, settings.write_flush_interval_seconds)
        )

        # Registrations made through Dynamic Client Registration. A connector
        # registers once and expects to keep working; without this it stops at
        # the next restart and the user sees only that the plugin broke.
        registrations = await get_provider().load()
        logger.info("Wczytano %d rejestracji OAuth z bazy", registrations)

        # Subscriptions and the events already acted on. The events are what
        # makes a webhook replay after a restart a no-op instead of a second
        # credit reset in the middle of somebody's billing period (§5.6).
        subscriptions = await get_subscription_store().load()
        logger.info("Wczytano %d subskrypcji z bazy", subscriptions)

    # Operator alerts (§5c). Only in production: on a workstation there is no
    # /proc to read and nothing worth waking anyone about, and a loop that
    # measures nothing every five minutes is just noise in the test suite.
    monitor: asyncio.Task | None = None
    if settings.is_production:
        from app.monitoring import alert_loop

        monitor = asyncio.create_task(alert_loop())

    # A mounted sub-application's lifespan never runs — Starlette only runs the
    # outermost one. The MCP session manager starts its task group there, so it
    # has to be entered here or every /mcp request fails with
    # "Task group is not initialized".
    mcp_server = getattr(app.state, "mcp_server", None)
    try:
        if mcp_server is None:
            yield
        else:
            async with mcp_server.session_manager.run():
                yield
    finally:
        if monitor is not None:
            monitor.cancel()
        # Shutdown is the one flush that must not be skipped: whatever is still
        # buffered here is charges already served to a customer.
        if flusher is not None:
            flusher.cancel()
            if isinstance(store, PersistentKeyStore):
                try:
                    await store.flush()
                except Exception as exc:  # pragma: no cover - network failure path
                    logger.error("Ostatni zrzut zuzycia nie przeszedl: %s", exc)
        await close_storage()
        await get_cache().close()


def create_app() -> FastAPI:
    settings = get_settings()

    app = FastAPI(
        title="Eldermind Astro Engine API",
        version="0.1.0",
        description=DESCRIPTION,
        lifespan=lifespan,
        docs_url="/docs",
        redoc_url=None,
        openapi_url="/openapi.json",
        contact={"name": "Eldermind", "url": settings.docs_url},
        servers=[{"url": settings.base_url}],
    )

    @app.middleware("http")
    async def request_context(request: Request, call_next):
        """Attach a request id and timing to every response.

        The id is the only thread a client has when reporting a 500: it appears
        in the error envelope and in our logs, and nowhere else. Generated here
        so it exists before any handler can fail.
        """
        # `https://host/mcp` and `https://host/mcp/` must behave identically.
        #
        # `Mount("/mcp")` does not match the path without a trailing slash, so
        # the router answers 307 to `/mcp/`. That looks harmless and is not: a
        # client following a redirect is entitled to drop the `Authorization`
        # header, and enough of them do that the retry arrives anonymous and is
        # refused — against a server whose credentials were perfectly correct.
        # The URL a user pastes into a chat connector is the one without the
        # slash, so it is the one that has to work.
        if request.scope.get("path") == "/mcp":
            request.scope["path"] = "/mcp/"
            request.scope["raw_path"] = b"/mcp/"

        request.state.request_id = new_request_id()
        started = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            # The exception handlers below build the body; this branch only runs
            # if the middleware chain itself breaks.
            raise
        response.headers["X-Request-Id"] = request.state.request_id
        response.headers["X-Engine-Version"] = ENGINE_VERSION
        response.headers["X-Response-Time-Ms"] = (
            f"{(time.perf_counter() - started) * 1000:.1f}"
        )
        return response

    register_error_handlers(app)
    app.include_router(systems.router)
    app.include_router(tools.router)
    app.include_router(oauth_consent.router)
    # Behind a credential only the Next.js server holds. Kept out of the public
    # OpenAPI schema: customers have no business discovering it exists.
    app.include_router(admin.router)

    # OAuth 2.1: authorization server metadata, /authorize, /token, dynamic
    # client registration, revocation and protected resource metadata. Without
    # these a chat connector cannot discover how to authenticate at all.
    register_oauth(app)

    # MCP lives in this same process, over the same engine and the same cache.
    # Optional at import time so the REST service still starts if the MCP SDK
    # is not installed — useful for a minimal deployment, and it keeps the test
    # suite runnable without it.
    #
    # **But never optional in production.** `mcp` sits in
    # `[project.optional-dependencies]`, so the obvious `pip install -e .` from
    # a clean checkout produces an environment without it — and this handler
    # would then start a service that looks entirely healthy (`/health` 200,
    # every REST route present) while missing the thing the product is sold on.
    # A chat connector pointed at it gets a 404 and no explanation. Failing the
    # deploy is the correct outcome; the fix is `pip install -e ".[mcp]"`.
    try:
        from app.mcp_mount import make_authenticated_mcp_app

        mounted = make_authenticated_mcp_app()
        app.mount("/mcp", mounted.app)
        # Picked up by `lifespan` above, which must run the session manager.
        app.state.mcp_server = mounted.server
    except ImportError as exc:  # pragma: no cover - exercised only without the SDK
        if settings.is_production:
            raise RuntimeError(
                "Refusing to start: the MCP SDK is missing, so /mcp would not "
                "exist and the service would look healthy without it. "
                'Install with: pip install -e ".[mcp]"'
            ) from exc
        app.state.mcp_server = None

    @app.get("/health", response_model=HealthResponse, tags=["meta"], summary="Liveness")
    async def health() -> HealthResponse:
        return HealthResponse(
            status="ok",
            engine_version=ENGINE_VERSION,
            calculation_slots=settings.max_concurrent_calculations,
        )

    @app.get("/", include_in_schema=False)
    async def root() -> JSONResponse:
        return JSONResponse(
            {
                "name": "Eldermind Astro Engine API",
                "engine_version": ENGINE_VERSION,
                "docs": "/docs",
                "openapi": "/openapi.json",
                "systems": "/v1/meta/systems",
            }
        )

    return app


app = create_app()
