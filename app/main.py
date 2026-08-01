"""Eldermind Astro API — application entry point.

One process, two interfaces over one engine: REST under `/v1/*` and (from
phase 5) MCP under `/mcp`. Both call `app.service`, so there is exactly one
implementation of caching, concurrency limiting and error handling.
"""

from __future__ import annotations

import time
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from eldermind_core import ENGINE_VERSION

from app.cache import get_cache
from app.config import get_settings
from app.errors import register_error_handlers
from app.oauth_routes import register_oauth
from app.routers import oauth_consent, systems, tools
from app.schemas import HealthResponse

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


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    settings.validate_production()
    get_cache()

    # A mounted sub-application's lifespan never runs — Starlette only runs the
    # outermost one. The MCP session manager starts its task group there, so it
    # has to be entered here or every /mcp request fails with
    # "Task group is not initialized".
    mcp_server = getattr(app.state, "mcp_server", None)
    if mcp_server is None:
        yield
    else:
        async with mcp_server.session_manager.run():
            yield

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
        request.state.request_id = f"req_{uuid.uuid4().hex[:22]}"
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

    # OAuth 2.1: authorization server metadata, /authorize, /token, dynamic
    # client registration, revocation and protected resource metadata. Without
    # these a chat connector cannot discover how to authenticate at all.
    register_oauth(app)

    # MCP lives in this same process, over the same engine and the same cache.
    # Optional at import time so the REST service still starts if the MCP SDK
    # is not installed — useful for a minimal deployment, and it keeps the test
    # suite runnable without it.
    try:
        from app.mcp_mount import make_authenticated_mcp_app

        mounted = make_authenticated_mcp_app()
        app.mount("/mcp", mounted.app)
        # Picked up by `lifespan` above, which must run the session manager.
        app.state.mcp_server = mounted.server
    except ImportError:  # pragma: no cover - exercised only without the SDK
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
