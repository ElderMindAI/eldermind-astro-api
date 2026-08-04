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

**Registrations are durable, tokens are not.** A connector registers itself once
and is expected to keep working for months, so losing the registration at the
next `pm2 restart` breaks it with no signal the user can act on — the plugin
simply stops. Tokens are the opposite: an access token lives an hour and a
refresh token can be re-obtained, so keeping them in memory costs a re-login at
worst. That asymmetry is why `oauth_clients` is a table and the token dicts are
not.
"""

from __future__ import annotations

import logging
import secrets
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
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

from app.auth import ALL_ENTITLEMENTS, ApiKeyRecord, get_store, hash_key
from app.storage import get_storage

logger = logging.getLogger(__name__)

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
        #: Keyed by `hash_key(token)`, **never by the token itself**, and the
        #: `.token` field of the value holds that same hash.
        #:
        #: Two reasons, and the second is why it is done this way rather than
        #: the obvious way. First: a bearer token in a database is a working
        #: credential, exactly what `hash_key` exists to stop for API keys —
        #: there is no reason to hold OAuth tokens to a weaker standard.
        #: Second: these survive a restart now, and a row can only be restored
        #: under the key it was stored by. Keeping memory keyed by the raw token
        #: would make the durable copy unrestorable, which is the whole point.
        self.access_tokens: dict[str, AccessToken] = {}
        self.refresh_tokens: dict[str, RefreshToken] = {}
        #: token hash / authorization code -> api key id. Keeps the OAuth layer
        #: from having to know anything about how keys are stored.
        #:
        #: Codes are *not* hashed: they live for seconds, never leave memory,
        #: and are one-shot by construction.
        self.subjects: dict[str, str] = {}
        #: client_id -> when the operator blocked it. Present means blocked.
        self.blocked: dict[str, datetime] = {}
        #: client_id -> first registration, for the console's list.
        self.registered_at: dict[str, datetime] = {}

    # --- Client registration (RFC 7591) ---------------------------------

    async def load(self) -> int:
        """Read registrations back into memory. Called once, at startup."""
        storage = get_storage()
        if storage is None:
            return 0
        rows = await storage.select("oauth_clients", {"select": "*"})
        for row in rows:
            try:
                client = OAuthClientInformationFull.model_validate(row["client_data"])
            except Exception as exc:  # pragma: no cover - malformed row
                # One unreadable registration must not stop the service from
                # starting; the others are still perfectly usable.
                logger.warning(
                    "Pomijam nieczytelna rejestracje OAuth %s: %s",
                    row.get("client_id"),
                    exc,
                )
                continue
            self.clients[client.client_id] = client
            if row.get("blocked_at"):
                self.blocked[client.client_id] = _parse_ts(row["blocked_at"])
            if row.get("created_at"):
                self.registered_at[client.client_id] = _parse_ts(row["created_at"])

        await self._load_tokens(storage)
        return len(rows)

    async def _load_tokens(self, storage) -> int:
        """Restore live tokens so a deploy does not log every connector out.

        Before this, access and refresh tokens lived only in memory: every
        `pm2 restart` silently ended every MCP session, and the user saw a
        connector that had worked yesterday asking to sign in again. Client
        registrations already survived, which made the failure look random
        rather than like what it was.

        Expired rows are dropped rather than loaded — restoring a token only to
        refuse it on first use costs a database round trip and buys nothing.
        """
        now = time.time()
        try:
            rows = await storage.select("oauth_tokens", {"select": "*"})
        except Exception as exc:  # noqa: BLE001 - a missing table must not stop startup
            logger.warning(
                "Nie udalo sie wczytac tokenow OAuth (czy tabela oauth_tokens "
                "istnieje?): %s",
                exc,
            )
            return 0

        restored = 0
        for row in rows:
            try:
                expires = int(_parse_ts(row["expires_at"]).timestamp())
            except Exception:  # noqa: BLE001 - malformed row
                continue
            if expires < now:
                continue

            token_hash = row["token_hash"]
            scopes = row.get("scopes") or []
            common = {
                "token": token_hash,
                "client_id": row["client_id"],
                "scopes": scopes,
                "expires_at": expires,
            }
            if row["kind"] == "access":
                self.access_tokens[token_hash] = AccessToken(**common)
            else:
                self.refresh_tokens[token_hash] = RefreshToken(**common)
            self.subjects[token_hash] = row["key_id"]
            restored += 1

        logger.info("Wczytano %d zywych tokenow OAuth", restored)
        return restored

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        # A blocked client is treated as one that was never registered. The SDK
        # then refuses the authorization and the token exchange alike, which is
        # what "block" has to mean if the button is to be worth pressing.
        if client_id in self.blocked:
            return None
        return self.clients.get(client_id)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        """Register and write it through before the connector is told it worked.

        Deliberately not a deferred write, for the same reason minting a key is
        not: a registration that exists only in memory works perfectly until the
        next restart and then fails in a way the user cannot diagnose.
        """
        self.clients[client_info.client_id] = client_info
        self.registered_at[client_info.client_id] = datetime.now(timezone.utc)

        storage = get_storage()
        if storage is None:
            return
        try:
            await storage.insert(
                "oauth_clients",
                [
                    {
                        "client_id": client_info.client_id,
                        "client_name": client_info.client_name,
                        "client_data": client_info.model_dump(mode="json"),
                        "redirect_uris": [
                            str(uri) for uri in (client_info.redirect_uris or [])
                        ],
                        "scopes": (client_info.scope or "").split(),
                    }
                ],
                upsert=True,
            )
        except Exception:
            # Do not leave a client working in memory that no database knows
            # about — it would survive exactly until the next deploy.
            self.clients.pop(client_info.client_id, None)
            self.registered_at.pop(client_info.client_id, None)
            raise

    async def block_client(self, client_id: str) -> bool:
        """Block a client and invalidate every token it holds, now.

        This is the button for an application behaving badly, so it takes effect
        immediately rather than waiting for tokens to expire on their own. The
        write happens before success is reported: a security action reported from
        a buffer would be a lie with consequences.
        """
        if client_id not in self.clients or client_id in self.blocked:
            return False

        blocked_at = datetime.now(timezone.utc)
        self.blocked[client_id] = blocked_at

        for token, access in list(self.access_tokens.items()):
            if access.client_id == client_id:
                self.access_tokens.pop(token, None)
                self.subjects.pop(token, None)
        for token, refresh in list(self.refresh_tokens.items()):
            if refresh.client_id == client_id:
                self.refresh_tokens.pop(token, None)
                self.subjects.pop(token, None)

        storage = get_storage()
        if storage is not None:
            await storage.update(
                "oauth_clients",
                {"client_id": f"eq.{client_id}"},
                {"blocked_at": blocked_at.isoformat()},
            )
        return True

    def describe_clients(self) -> list[dict[str, Any]]:
        """Every registration, as the operator console shows it (§6.5 pkt 3)."""
        now = time.time()
        return [
            {
                "client_id": client_id,
                "client_name": client.client_name,
                "redirect_uris": [str(uri) for uri in (client.redirect_uris or [])],
                "scopes": (client.scope or "").split(),
                "registered_at": (
                    self.registered_at[client_id].isoformat()
                    if client_id in self.registered_at
                    else None
                ),
                "blocked_at": (
                    self.blocked[client_id].isoformat()
                    if client_id in self.blocked
                    else None
                ),
                "active_tokens": sum(
                    1
                    for access in self.access_tokens.values()
                    if access.client_id == client_id
                    and (not access.expires_at or access.expires_at > now)
                ),
                # Which accounts this client currently holds tokens for. Key ids,
                # never anything about the person behind them.
                "key_ids": sorted(
                    {
                        self.subjects[token]
                        for token, access in self.access_tokens.items()
                        if access.client_id == client_id and token in self.subjects
                    }
                ),
            }
            for client_id, client in sorted(self.clients.items())
        ]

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

    async def _issue(self, client_id: str, scopes: list[str], key_id: str) -> OAuthToken:
        access = f"mcp_at_{secrets.token_urlsafe(32)}"
        refresh = f"mcp_rt_{secrets.token_urlsafe(32)}"
        now = time.time()

        access_hash = hash_key(access)
        refresh_hash = hash_key(refresh)
        access_expires = int(now + ACCESS_TOKEN_TTL_SECONDS)
        refresh_expires = int(now + REFRESH_TOKEN_TTL_SECONDS)

        self.access_tokens[access_hash] = AccessToken(
            token=access_hash,
            client_id=client_id,
            scopes=scopes,
            expires_at=access_expires,
        )
        self.refresh_tokens[refresh_hash] = RefreshToken(
            token=refresh_hash,
            client_id=client_id,
            scopes=scopes,
            expires_at=refresh_expires,
        )
        self.subjects[access_hash] = key_id
        self.subjects[refresh_hash] = key_id

        await self._persist_tokens(
            [
                ("access", access_hash, access_expires),
                ("refresh", refresh_hash, refresh_expires),
            ],
            client_id=client_id,
            key_id=key_id,
            scopes=scopes,
        )

        return OAuthToken(
            access_token=access,
            token_type="Bearer",
            expires_in=ACCESS_TOKEN_TTL_SECONDS,
            refresh_token=refresh,
            scope=" ".join(scopes),
        )

    async def _persist_tokens(
        self,
        tokens: list[tuple[str, str, int]],
        client_id: str,
        key_id: str,
        scopes: list[str],
    ) -> None:
        """Write tokens through so a restart does not log every connector out.

        Failure is logged, not raised: the token already works in memory, and
        refusing to hand it over because the *durability* write failed would
        turn a database hiccup into a broken login.
        """
        storage = get_storage()
        if storage is None:
            return
        try:
            await storage.insert(
                "oauth_tokens",
                [
                    {
                        "token_hash": token_hash,
                        "kind": kind,
                        "client_id": client_id,
                        "key_id": key_id,
                        "scopes": scopes,
                        "expires_at": datetime.fromtimestamp(
                            expires, tz=timezone.utc
                        ).isoformat(),
                    }
                    for kind, token_hash, expires in tokens
                ],
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Nie udalo sie zapisac tokenow OAuth: %s", exc)

    async def _forget_token(self, token_hash: str) -> None:
        """Drop a token from the database as well as from memory."""
        storage = get_storage()
        if storage is None:
            return
        try:
            await storage.delete("oauth_tokens", {"token_hash": f"eq.{token_hash}"})
        except Exception as exc:  # noqa: BLE001
            logger.warning("Nie udalo sie skasowac tokenu OAuth: %s", exc)

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        # One-shot: a replayed code must not yield a second token.
        self.codes.pop(authorization_code.code, None)
        key_id = self.subjects.pop(authorization_code.code, None)
        if key_id is None:
            raise ValueError("Authorization code is not bound to an account.")
        return await self._issue(client.client_id, authorization_code.scopes, key_id)

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        token_hash = hash_key(refresh_token)
        token = self.refresh_tokens.get(token_hash)
        if token is None or token.client_id != client.client_id:
            return None
        if token.expires_at and token.expires_at < time.time():
            self.refresh_tokens.pop(token_hash, None)
            await self._forget_token(token_hash)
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
        # `.token` already holds the hash — see `_issue`.
        self.refresh_tokens.pop(refresh_token.token, None)
        self.subjects.pop(refresh_token.token, None)
        await self._forget_token(refresh_token.token)
        return await self._issue(client.client_id, granted, key_id)

    async def load_access_token(self, token: str) -> AccessToken | None:
        token_hash = hash_key(token)
        access = self.access_tokens.get(token_hash)
        if access is None:
            return None
        if access.expires_at and access.expires_at < time.time():
            self.access_tokens.pop(token_hash, None)
            self.subjects.pop(token_hash, None)
            await self._forget_token(token_hash)
            return None
        return access

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        self.access_tokens.pop(token.token, None)
        self.refresh_tokens.pop(token.token, None)
        self.subjects.pop(token.token, None)
        await self._forget_token(token.token)

    # --- Bridge back to the API key layer -------------------------------

    def resolve(self, token: str) -> ApiKeyRecord | None:
        """Map an access token to the key it was issued for, scope-restricted.

        This is the join between the two auth mechanisms: everything downstream
        sees an `ApiKeyRecord` and does not care how the caller proved identity.
        """
        token_hash = hash_key(token)
        access = self.access_tokens.get(token_hash)
        if access is None:
            return None
        if access.expires_at and access.expires_at < time.time():
            self.access_tokens.pop(token_hash, None)
            return None

        key_id = self.subjects.get(token_hash)
        if key_id is None:
            return None

        record = get_store().get_by_id(key_id)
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


def _parse_ts(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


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
