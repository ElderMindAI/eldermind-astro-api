"""Wiring the OAuth endpoints into the FastAPI application.

The SDK generates the machine-facing half of the flow — authorization server
metadata (RFC 8414), `/authorize`, `/token`, dynamic client registration
(RFC 7591), revocation and protected resource metadata (RFC 9728). This module
mounts those routes and adds the one thing a resource server must do itself:
answer an unauthenticated request with a `WWW-Authenticate` header that points
at the metadata, so a connector knows where to begin.
"""

from __future__ import annotations

from fastapi import FastAPI
from pydantic import AnyHttpUrl

from mcp.server.auth.routes import (
    create_auth_routes,
    create_protected_resource_routes,
)
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions

from app.config import get_settings
from app.oauth import DEFAULT_SCOPES, VALID_SCOPES, get_provider


def register_oauth(app: FastAPI) -> None:
    """Mount the OAuth 2.1 endpoints on the application."""
    settings = get_settings()
    issuer = AnyHttpUrl(settings.base_url)

    routes = create_auth_routes(
        provider=get_provider(),
        issuer_url=issuer,
        service_documentation_url=AnyHttpUrl(settings.docs_url),
        client_registration_options=ClientRegistrationOptions(
            # Required: chat connectors register themselves. Without DCR the
            # user would have to obtain a client_id from us by hand, which no
            # connector UI supports.
            enabled=True,
            valid_scopes=VALID_SCOPES,
            default_scopes=DEFAULT_SCOPES,
        ),
        revocation_options=RevocationOptions(enabled=True),
    )

    # RFC 9728. The resource is the MCP endpoint itself, and it names this
    # service as its own authorization server.
    routes += create_protected_resource_routes(
        resource_url=AnyHttpUrl(f"{settings.base_url.rstrip('/')}/mcp"),
        authorization_servers=[issuer],
        scopes_supported=VALID_SCOPES,
        resource_name="Eldermind Astro Engine",
        resource_documentation=AnyHttpUrl(settings.docs_url),
    )

    for route in routes:
        app.router.routes.append(route)


def protected_resource_metadata_url() -> str:
    settings = get_settings()
    base = settings.base_url.rstrip("/")
    # The path carries the resource path as a suffix, per RFC 9728 §3.1.
    return f"{base}/.well-known/oauth-protected-resource/mcp"


def unauthenticated_challenge() -> str:
    """Value for `WWW-Authenticate` on a 401 from a protected resource.

    This single header is what turns "some URL that returns 401" into a
    discoverable connector: it tells the client where the metadata lives, and
    everything else follows from there without the user configuring anything.
    """
    return (
        f'Bearer realm="eldermind-astro", '
        f'resource_metadata="{protected_resource_metadata_url()}"'
    )
