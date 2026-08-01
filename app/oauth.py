"""OAuth 2.1 authorization server (§9.2, phase 6).

Why this exists: Cursor and VS Code are happy with a pasted `sk_live_...` key,
but the chat connectors — Claude.ai, ChatGPT — will not accept a server as a
first-class connector unless it can run a real authorization flow. The user
pastes only a URL; everything else has to be discoverable.

Three specs make that discovery work, and all three are required:

* **RFC 9728** — Protected Resource Metadata. A 401 from `/mcp` points at
  `/.well-known/oauth-protected-resource`, which names the authorization server.
  Without it the client has nowhere to start.
* **RFC 8414** — Authorization Server Metadata. Advertises the endpoints,
  grant types and PKCE methods.
* **RFC 7591** — Dynamic Client Registration. Connectors register themselves;
  nobody is going to email us a client_id.

**Identity model.** An OAuth token does not create a new kind of account — it is
another way to present an API key that already exists. The consent step asks the
user for their key once; the token that comes out carries that key's id as its
subject. So entitlements, credits and rate limits work identically whether a
request arrives with `Bearer sk_live_...` or with an OAuth access token, and
there is exactly one place where those rules live.

**Scopes narrow, never widen.** Effective access is the plan's entitlements
intersected with the token's scopes. Consenting to `system:bazi` cannot grant
Vedic access the plan does not include, and a plan that includes everything still
cannot exceed what the user consented to.

Storage is in-memory, like `app.auth.KeyStore`, and is replaced by Supabase in
phase 8 without touching the flow.
"""

from __future__ import annotations

import secrets
import time
from dataclasses import dataclass, replace
from typing import Any
from urllib.parse import urlencode

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from eldermind_core.profile import ALL_SYSTEMS

from app.auth import ALL_ENTITLEMENTS, ApiKeyRecord, get_store

#: Read any system the plan allows. The default, and what a connector gets if it
#: does not ask for anything narrower.
SCOPE_READ = "astro:read"

#: One scope per system, so a user can consent to Human Design without handing
#: over their Vedic quota too.
SYSTEM_SCOPES = [f"system:{system}" for system in ALL_SYSTEMS]

VALID_SCOPES = [SCOPE_READ, *SYSTEM_SCOPES]
DEFAULT_SCOPES = [SCOPE_READ]

#: Short-lived by design. A leaked access token should stop working quickly;
#: the refresh token is what carries the long-lived grant.
ACCESS_TOKEN_TTL_SECONDS = 60 * 60
REFRESH_TOKEN_TTL_SECONDS = 60 * 60 * 24 * 30
AUTHORIZATION_CODE_TTL_SECONDS = 60


def entitlements_for_scopes(record: ApiKeyRecord, scopes: list[str]) -> ApiKeyRecord:
    """Return a view of the key restricted to what the token was granted.

    Intersection, never union: the plan sets the ceiling and the scopes set the
    ceiling within it. Returned as a copy so the stored record — and the credit
    counter it owns — is never mutated by a scope decision.
    """
    if SCOPE_READ in scopes:
        return record

    requested = {
        scope.split(":", 1)[1] for scope in scopes if scope.startswith("system:")
    }
    if not requested:
        return replace(record, entitlements=[])

    if ALL_ENTITLEMENTS in record.entitlements:
        allowed = sorted(requested)
    else:
        allowed = sorted(requested.intersection(record.entitlements))
    return replace(record, entitlements=allowed)


@dataclass
class PendingAuthorization:
    """One in-flight consent, held between `/authorize` and the consent form."""

    client_id: str
    params: AuthorizationParams
    created_at: float


class EldermindOAuthProvider:
    """OAuth 2.1 provider backed by the existing API key store.

    Implements `OAuthAuthorizationServerProvider` structurally; the SDK checks
    the shape, not the base class.
    """

    def __init__(self) -> None:
        self.clients: dict[str, OAuthClientInformationFull] = {}
        self.pending: dict[str, PendingAuthorization] = {}
        self.codes: dict[str, AuthorizationCode] = {}
        self.access_tokens: dict[str, AccessToken] = {}
        self.refresh_tokens: dict[str, RefreshToken] = {}
        #: token/code -> api key id. Keeps the OAuth layer from having to know
        #: anything about how keys are stored.
        self.subjects: dict[str, str] = {}

    # --- Client registration (RFC 7591) ---------------------------------

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        return self.clients.get(client_id)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        self.clients[client_info.client_id] = client_info

    # --- Authorization --------------------------------------------------

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        """Park the request and send the user to our consent screen.

        The SDK expects a URL to redirect the browser to. We cannot mint a code
        yet — nobody has proved who they are — so the request waits here under a
        one-time handle until the consent form comes back.
        """
        handle = secrets.token_urlsafe(24)
        self.pending[handle] = PendingAuthorization(
            client_id=client.client_id, params=params, created_at=time.time()
        )
        return f"/oauth/consent?{urlencode({'request': handle})}"

    def complete_authorization(self, handle: str, record: ApiKeyRecord) -> str:
        """Mint a code for an approved consent and return the client redirect.

        Raises:
            KeyError: The handle is unknown or already used. Codes are one-shot;
                replaying a consent must not produce a second code.
        """
        pending = self.pending.pop(handle)
        params = pending.params

        code = f"mcp_ac_{secrets.token_urlsafe(32)}"
        self.codes[code] = AuthorizationCode(
            code=code,
            scopes=params.scopes or DEFAULT_SCOPES,
            expires_at=time.time() + AUTHORIZATION_CODE_TTL_SECONDS,
            client_id=pending.client_id,
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=params.resource,
        )
        self.subjects[code] = record.key_id

        return construct_redirect_uri(
            str(params.redirect_uri), code=code, state=params.state
        )

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        code = self.codes.get(authorization_code)
        if code is None or code.client_id != client.client_id:
            return None
        if code.expires_at < time.time():
            self.codes.pop(authorization_code, None)
            return None
        return code

    # --- Token issuance -------------------------------------------------

    def _issue(self, client_id: str, scopes: list[str], key_id: str) -> OAuthToken:
        access = f"mcp_at_{secrets.token_urlsafe(32)}"
        refresh = f"mcp_rt_{secrets.token_urlsafe(32)}"
        now = time.time()

        self.access_tokens[access] = AccessToken(
            token=access,
            client_id=client_id,
            scopes=scopes,
            expires_at=int(now + ACCESS_TOKEN_TTL_SECONDS),
        )
        self.refresh_tokens[refresh] = RefreshToken(
            token=refresh,
            client_id=client_id,
            scopes=scopes,
            expires_at=int(now + REFRESH_TOKEN_TTL_SECONDS),
        )
        self.subjects[access] = key_id
        self.subjects[refresh] = key_id

        return OAuthToken(
            access_token=access,
            token_type="Bearer",
            expires_in=ACCESS_TOKEN_TTL_SECONDS,
            refresh_token=refresh,
            scope=" ".join(scopes),
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        # One-shot: a replayed code must not yield a second token.
        self.codes.pop(authorization_code.code, None)
        key_id = self.subjects.pop(authorization_code.code, None)
        if key_id is None:
            raise ValueError("Authorization code is not bound to an account.")
        return self._issue(client.client_id, authorization_code.scopes, key_id)

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        token = self.refresh_tokens.get(refresh_token)
        if token is None or token.client_id != client.client_id:
            return None
        if token.expires_at and token.expires_at < time.time():
            self.refresh_tokens.pop(refresh_token, None)
            return None
        return token

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        key_id = self.subjects.get(refresh_token.token)
        if key_id is None:
            raise ValueError("Refresh token is not bound to an account.")

        # A refresh may narrow the grant but never widen it.
        granted = scopes or refresh_token.scopes
        if not set(granted).issubset(set(refresh_token.scopes)):
            raise ValueError("Requested scopes exceed those originally granted.")

        # Rotation: the old refresh token dies with its replacement's birth, so
        # a stolen one is useful only until the legitimate client next refreshes.
        self.refresh_tokens.pop(refresh_token.token, None)
        self.subjects.pop(refresh_token.token, None)
        return self._issue(client.client_id, granted, key_id)

    async def load_access_token(self, token: str) -> AccessToken | None:
        access = self.access_tokens.get(token)
        if access is None:
            return None
        if access.expires_at and access.expires_at < time.time():
            self.access_tokens.pop(token, None)
            self.subjects.pop(token, None)
            return None
        return access

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        self.access_tokens.pop(token.token, None)
        self.refresh_tokens.pop(token.token, None)
        self.subjects.pop(token.token, None)

    # --- Bridge back to the API key layer -------------------------------

    def resolve(self, token: str) -> ApiKeyRecord | None:
        """Map an access token to the key it was issued for, scope-restricted.

        This is the join between the two auth mechanisms: everything downstream
        sees an `ApiKeyRecord` and does not care how the caller proved identity.
        """
        access = self.access_tokens.get(token)
        if access is None:
            return None
        if access.expires_at and access.expires_at < time.time():
            self.access_tokens.pop(token, None)
            return None

        key_id = self.subjects.get(token)
        if key_id is None:
            return None

        store = get_store()
        record = next(
            (r for r in store._by_lookup.values() if r.key_id == key_id), None
        )
        if record is None or record.revoked_at is not None:
            return None
        return entitlements_for_scopes(record, access.scopes)

    def prune(self) -> None:
        """Drop expired grants. Cheap enough to call on each consent request."""
        now = time.time()
        for handle, pending in list(self.pending.items()):
            if now - pending.created_at > 600:
                self.pending.pop(handle, None)
        for code, value in list(self.codes.items()):
            if value.expires_at < now:
                self.codes.pop(code, None)
                self.subjects.pop(code, None)


_provider: EldermindOAuthProvider | None = None


def get_provider() -> EldermindOAuthProvider:
    global _provider
    if _provider is None:
        _provider = EldermindOAuthProvider()
    return _provider


def reset_provider() -> None:
    """Drop the singleton. For tests."""
    global _provider
    _provider = None
