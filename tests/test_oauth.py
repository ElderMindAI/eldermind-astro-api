"""OAuth 2.1 — the flow a chat connector actually walks (phase 6).

The test that matters is the whole round trip: discover the metadata, register a
client, get a code through the consent screen, exchange it, and then use the
resulting token on both `/v1/*` and `/mcp`. Each step alone can pass while the
chain is broken.

Also guarded: the rules that stop OAuth from becoming a privilege-escalation
path — scopes narrow but never widen, codes are one-shot, refresh tokens rotate,
and revocation is immediate.
"""

from __future__ import annotations

import base64
import hashlib
import re
import secrets
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from app.auth import KeyStore
from app.oauth import SCOPE_READ, entitlements_for_scopes, get_provider

from tests.conftest import SUBJECT

REDIRECT_URI = "https://claude.ai/api/mcp/auth_callback"


def pkce() -> tuple[str, str]:
    """A PKCE pair. Mandatory in OAuth 2.1 — there is no flow without it."""
    verifier = secrets.token_urlsafe(64)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .decode()
        .rstrip("=")
    )
    return verifier, challenge


def register_client(client: TestClient, scope: str = SCOPE_READ) -> dict:
    """Dynamic Client Registration (RFC 7591)."""
    response = client.post(
        "/register",
        json={
            "client_name": "Claude",
            "redirect_uris": [REDIRECT_URI],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "client_secret_post",
            "scope": scope,
        },
    )
    assert response.status_code in (200, 201), response.text
    return response.json()


def authorize_and_consent(
    client: TestClient, registration: dict, api_key: str, scope: str = SCOPE_READ
) -> str:
    """Walk /authorize -> consent form -> redirect, and return the code."""
    verifier, challenge = pkce()
    state = secrets.token_urlsafe(16)

    authorize = client.get(
        "/authorize",
        params={
            "client_id": registration["client_id"],
            "redirect_uri": REDIRECT_URI,
            "response_type": "code",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": state,
            "scope": scope,
        },
        follow_redirects=False,
    )
    assert authorize.status_code in (302, 303, 307), authorize.text
    consent_url = authorize.headers["location"]
    assert consent_url.startswith("/oauth/consent")

    form = client.get(consent_url)
    assert form.status_code == 200
    handle = re.search(r'name="request" value="([^"]+)"', form.text).group(1)

    submitted = client.post(
        "/oauth/consent",
        data={"request": handle, "api_key": api_key},
        follow_redirects=False,
    )
    assert submitted.status_code == 303, submitted.text

    location = submitted.headers["location"]
    assert location.startswith(REDIRECT_URI)
    query = parse_qs(urlparse(location).query)
    assert query["state"] == [state]
    return query["code"][0], verifier


def exchange(client: TestClient, registration: dict, code: str, verifier: str) -> dict:
    response = client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT_URI,
            "client_id": registration["client_id"],
            "client_secret": registration.get("client_secret", ""),
            "code_verifier": verifier,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


# --- Discovery -------------------------------------------------------------


def test_protected_resource_metadata_is_published(anonymous_client: TestClient) -> None:
    """RFC 9728 — the entry point a connector finds from a 401."""
    response = anonymous_client.get("/.well-known/oauth-protected-resource/mcp")

    assert response.status_code == 200, response.text
    metadata = response.json()
    assert metadata["resource"].endswith("/mcp")
    assert metadata["authorization_servers"]
    assert SCOPE_READ in metadata["scopes_supported"]


def test_authorization_server_metadata_is_published(anonymous_client: TestClient) -> None:
    """RFC 8414 — endpoints, grant types and the PKCE method."""
    metadata = anonymous_client.get("/.well-known/oauth-authorization-server").json()

    assert metadata["authorization_endpoint"].endswith("/authorize")
    assert metadata["token_endpoint"].endswith("/token")
    assert metadata["registration_endpoint"].endswith("/register")
    assert "S256" in metadata["code_challenge_methods_supported"]
    assert "authorization_code" in metadata["grant_types_supported"]
    assert "refresh_token" in metadata["grant_types_supported"]


def test_unauthenticated_request_points_at_the_metadata(
    anonymous_client: TestClient,
) -> None:
    """Without this header a connector has no way to discover the flow."""
    response = anonymous_client.post("/v1/bazi/chart", json={"subject": SUBJECT})

    assert response.status_code == 401
    challenge = response.headers["WWW-Authenticate"]
    assert "resource_metadata=" in challenge
    assert "oauth-protected-resource" in challenge


def test_dynamic_client_registration(anonymous_client: TestClient) -> None:
    """RFC 7591 — nobody is going to email us a client_id."""
    registration = register_client(anonymous_client)

    assert registration["client_id"]
    assert REDIRECT_URI in registration["redirect_uris"]


# --- The full round trip ---------------------------------------------------


def test_full_authorization_code_flow(anonymous_client: TestClient) -> None:
    registration = register_client(anonymous_client)
    code, verifier = authorize_and_consent(
        anonymous_client, registration, "sk_test_development"
    )
    token = exchange(anonymous_client, registration, code, verifier)

    assert token["token_type"] == "Bearer"
    assert token["access_token"].startswith("mcp_at_")
    assert token["refresh_token"].startswith("mcp_rt_")
    assert token["expires_in"] > 0


def test_oauth_token_works_on_the_rest_api(anonymous_client: TestClient) -> None:
    """The point of the whole exercise: the token has to actually buy charts."""
    registration = register_client(anonymous_client)
    code, verifier = authorize_and_consent(
        anonymous_client, registration, "sk_test_development"
    )
    token = exchange(anonymous_client, registration, code, verifier)

    response = anonymous_client.post(
        "/v1/bazi/chart",
        json={"subject": SUBJECT},
        headers={"Authorization": f"Bearer {token['access_token']}"},
    )

    assert response.status_code == 200, response.text
    assert response.json()["bazi"]


def test_oauth_token_works_over_mcp(anonymous_client: TestClient) -> None:
    pytest.importorskip("mcp")
    registration = register_client(anonymous_client)
    code, verifier = authorize_and_consent(
        anonymous_client, registration, "sk_test_development"
    )
    token = exchange(anonymous_client, registration, code, verifier)

    from tests.test_mcp_transport import INITIALIZE

    response = anonymous_client.post(
        "/mcp/",
        json=INITIALIZE,
        headers={
            "Authorization": f"Bearer {token['access_token']}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        },
    )
    assert response.status_code == 200, response.text


def test_credits_are_charged_to_the_underlying_account(
    anonymous_client: TestClient,
) -> None:
    """An OAuth token is a delegation of an existing key, not a new account."""
    registration = register_client(anonymous_client)
    code, verifier = authorize_and_consent(
        anonymous_client, registration, "sk_test_development"
    )
    token = exchange(anonymous_client, registration, code, verifier)
    headers = {"Authorization": f"Bearer {token['access_token']}"}

    before = anonymous_client.get("/v1/meta/usage", headers=headers).json()
    anonymous_client.post("/v1/bazi/chart", json={"subject": SUBJECT}, headers=headers)
    after = anonymous_client.get("/v1/meta/usage", headers=headers).json()

    assert before["credits_remaining"] - after["credits_remaining"] == 1
    assert after["key_prefix"] == "sk_test_deve"


# --- Refresh and revocation ------------------------------------------------


def test_refresh_token_rotates(anonymous_client: TestClient) -> None:
    """A stolen refresh token stays useful only until the real client refreshes."""
    registration = register_client(anonymous_client)
    code, verifier = authorize_and_consent(
        anonymous_client, registration, "sk_test_development"
    )
    first = exchange(anonymous_client, registration, code, verifier)

    refreshed = anonymous_client.post(
        "/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": first["refresh_token"],
            "client_id": registration["client_id"],
            "client_secret": registration.get("client_secret", ""),
        },
    )
    assert refreshed.status_code == 200, refreshed.text
    second = refreshed.json()
    assert second["refresh_token"] != first["refresh_token"]

    reused = anonymous_client.post(
        "/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": first["refresh_token"],
            "client_id": registration["client_id"],
            "client_secret": registration.get("client_secret", ""),
        },
    )
    assert reused.status_code >= 400, "the rotated-out refresh token still worked"


def test_authorization_code_is_single_use(anonymous_client: TestClient) -> None:
    registration = register_client(anonymous_client)
    code, verifier = authorize_and_consent(
        anonymous_client, registration, "sk_test_development"
    )
    exchange(anonymous_client, registration, code, verifier)

    replayed = anonymous_client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT_URI,
            "client_id": registration["client_id"],
            "client_secret": registration.get("client_secret", ""),
            "code_verifier": verifier,
        },
    )
    assert replayed.status_code >= 400, "an authorization code was accepted twice"


def test_revoked_token_stops_working(anonymous_client: TestClient) -> None:
    registration = register_client(anonymous_client)
    code, verifier = authorize_and_consent(
        anonymous_client, registration, "sk_test_development"
    )
    token = exchange(anonymous_client, registration, code, verifier)
    headers = {"Authorization": f"Bearer {token['access_token']}"}

    assert anonymous_client.get("/v1/meta/usage", headers=headers).status_code == 200

    anonymous_client.post(
        "/revoke",
        data={
            "token": token["access_token"],
            "client_id": registration["client_id"],
            "client_secret": registration.get("client_secret", ""),
        },
    )
    assert anonymous_client.get("/v1/meta/usage", headers=headers).status_code == 401


def test_revoking_the_underlying_key_kills_the_token(
    anonymous_client: TestClient, store: KeyStore
) -> None:
    """Revoking an account must not leave delegated tokens alive behind it."""
    raw, _ = store.create(plan="all_access")
    registration = register_client(anonymous_client)
    code, verifier = authorize_and_consent(anonymous_client, registration, raw)
    token = exchange(anonymous_client, registration, code, verifier)
    headers = {"Authorization": f"Bearer {token['access_token']}"}

    assert anonymous_client.get("/v1/meta/usage", headers=headers).status_code == 200
    store.revoke(raw)
    assert anonymous_client.get("/v1/meta/usage", headers=headers).status_code == 401


# --- Consent screen --------------------------------------------------------


def test_consent_screen_names_the_application_and_the_scopes(
    anonymous_client: TestClient,
) -> None:
    """The user is deciding who may spend their credits; say who and on what."""
    registration = register_client(anonymous_client, scope="system:bazi")
    authorize = anonymous_client.get(
        "/authorize",
        params={
            "client_id": registration["client_id"],
            "redirect_uri": REDIRECT_URI,
            "response_type": "code",
            "code_challenge": pkce()[1],
            "code_challenge_method": "S256",
            "state": "xyz",
            "scope": "system:bazi",
        },
        follow_redirects=False,
    )
    page = anonymous_client.get(authorize.headers["location"]).text

    assert "Claude" in page
    assert "BaZi" in page


def test_wrong_key_at_consent_does_not_burn_the_request(
    anonymous_client: TestClient,
) -> None:
    """A typo must not force the user back through the whole connector flow."""
    registration = register_client(anonymous_client)
    authorize = anonymous_client.get(
        "/authorize",
        params={
            "client_id": registration["client_id"],
            "redirect_uri": REDIRECT_URI,
            "response_type": "code",
            "code_challenge": pkce()[1],
            "code_challenge_method": "S256",
            "state": "xyz",
            "scope": SCOPE_READ,
        },
        follow_redirects=False,
    )
    page = anonymous_client.get(authorize.headers["location"])
    handle = re.search(r'name="request" value="([^"]+)"', page.text).group(1)

    rejected = anonymous_client.post(
        "/oauth/consent",
        data={"request": handle, "api_key": "sk_live_wrong"},
        follow_redirects=False,
    )
    assert rejected.status_code == 401
    assert "nieprawidłowy" in rejected.text

    accepted = anonymous_client.post(
        "/oauth/consent",
        data={"request": handle, "api_key": "sk_test_development"},
        follow_redirects=False,
    )
    assert accepted.status_code == 303


def test_expired_consent_handle_is_reported(anonymous_client: TestClient) -> None:
    response = anonymous_client.get("/oauth/consent?request=nonsense")
    assert response.status_code == 400
    assert "wygas" in response.text


# --- Scopes ----------------------------------------------------------------


def test_scopes_narrow_access(store: KeyStore) -> None:
    _, record = store.create(plan="all_access")  # entitled to everything

    narrowed = entitlements_for_scopes(record, ["system:bazi"])
    assert narrowed.allows("bazi")
    assert not narrowed.allows("vedic")


def test_scopes_cannot_widen_beyond_the_plan(store: KeyStore) -> None:
    """The plan is the ceiling; consent cannot raise it."""
    _, record = store.create(plan="starter", entitlements=["human_design"])

    widened = entitlements_for_scopes(record, ["system:vedic", "system:human_design"])
    assert widened.allows("human_design")
    assert not widened.allows("vedic"), "a scope granted access the plan excludes"


def test_read_scope_keeps_the_plan_intact(store: KeyStore) -> None:
    _, record = store.create(plan="all_access")
    assert entitlements_for_scopes(record, [SCOPE_READ]) is record


def test_scope_restriction_does_not_mutate_the_stored_key(store: KeyStore) -> None:
    """The credit counter lives on the record; a scope view must not touch it."""
    _, record = store.create(plan="all_access")
    entitlements_for_scopes(record, ["system:bazi"])
    assert record.allows("vedic")


def test_narrow_scope_is_enforced_end_to_end(anonymous_client: TestClient) -> None:
    registration = register_client(anonymous_client, scope="system:bazi")
    code, verifier = authorize_and_consent(
        anonymous_client, registration, "sk_test_development", scope="system:bazi"
    )
    token = exchange(anonymous_client, registration, code, verifier)
    headers = {"Authorization": f"Bearer {token['access_token']}"}

    allowed = anonymous_client.post(
        "/v1/bazi/chart", json={"subject": SUBJECT}, headers=headers
    )
    assert allowed.status_code == 200, allowed.text

    denied = anonymous_client.post(
        "/v1/vedic/chart", json={"subject": SUBJECT}, headers=headers
    )
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "SYSTEM_NOT_ENTITLED"


def test_published_scope_catalogue(client: TestClient) -> None:
    payload = client.get("/oauth/scopes").json()
    scopes = {entry["scope"] for entry in payload["scopes"]}

    assert SCOPE_READ in scopes
    assert "system:human_design" in scopes


def test_provider_prunes_expired_state(anonymous_client: TestClient) -> None:
    """Abandoned consents must not accumulate for the life of the process."""
    provider = get_provider()
    registration = register_client(anonymous_client)
    anonymous_client.get(
        "/authorize",
        params={
            "client_id": registration["client_id"],
            "redirect_uri": REDIRECT_URI,
            "response_type": "code",
            "code_challenge": pkce()[1],
            "code_challenge_method": "S256",
            "state": "xyz",
            "scope": SCOPE_READ,
        },
        follow_redirects=False,
    )
    assert provider.pending

    for pending in provider.pending.values():
        pending.created_at -= 3600
    provider.prune()
    assert not provider.pending
