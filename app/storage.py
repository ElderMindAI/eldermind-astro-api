"""Durable storage on Supabase Postgres, spoken over PostgREST.

**Why not `supabase-py`.** It drags in gotrue, storage3 and realtime, each with
its own pins, and this service lives on a narrow ledge already: `mcp` 2.x
requires starlette 1.x, which requires fastapi >= 0.141. PostgREST is a plain
REST API and `httpx` is already a dependency, so the entire client fits in this
file and cannot pull the framework stack sideways underneath us.

**What lives here and what does not.** Only three tables (`supabase/api_keys_and_usage.sql`):
keys, usage metrics and OAuth client registrations. No birth data, no names, no
coordinates — that rule is enforced by a test, not by discipline (§7.2).
"""

from __future__ import annotations

from typing import Any

import httpx

from app.config import get_settings


class SupabaseUnavailable(RuntimeError):
    """Raised when a durable write was required but the store is not configured."""


class SupabaseClient:
    """Minimal async PostgREST client: select, insert, update.

    Every call carries the service-role key, so it bypasses RLS by design —
    which is exactly why the three tables have RLS enabled with zero policies.
    Nothing but this service can read them.
    """

    def __init__(self, url: str, service_role_key: str) -> None:
        self._base = f"{url.rstrip('/')}/rest/v1"
        self._headers = {
            "apikey": service_role_key,
            "Authorization": f"Bearer {service_role_key}",
            "Content-Type": "application/json",
        }
        self._client: httpx.AsyncClient | None = None

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            # Short timeout on purpose: a slow database must not hold a
            # calculation slot open on a one-vCPU box (§2.5).
            self._client = httpx.AsyncClient(timeout=10.0)
        return self._client

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def select(
        self, table: str, params: dict[str, str] | None = None
    ) -> list[dict[str, Any]]:
        response = await self._http().get(
            f"{self._base}/{table}", headers=self._headers, params=params or {}
        )
        response.raise_for_status()
        return response.json()

    async def insert(
        self, table: str, rows: list[dict[str, Any]], upsert: bool = False
    ) -> None:
        if not rows:
            return
        headers = dict(self._headers)
        # `return=minimal` keeps PostgREST from echoing the rows back. On a
        # usage-event flush that is the difference between a few hundred bytes
        # and a few hundred kilobytes of response we would throw away.
        headers["Prefer"] = (
            "resolution=merge-duplicates,return=minimal" if upsert else "return=minimal"
        )
        response = await self._http().post(
            f"{self._base}/{table}", headers=headers, json=rows
        )
        response.raise_for_status()

    async def delete(self, table: str, filters: dict[str, str]) -> None:
        """Delete matching rows. Used only to release a claimed webhook event
        whose processing failed, so a retry is not mistaken for a duplicate."""
        headers = dict(self._headers)
        headers["Prefer"] = "return=minimal"
        response = await self._http().delete(
            f"{self._base}/{table}", headers=headers, params=filters
        )
        response.raise_for_status()

    async def update(
        self, table: str, filters: dict[str, str], patch: dict[str, Any]
    ) -> None:
        headers = dict(self._headers)
        headers["Prefer"] = "return=minimal"
        response = await self._http().patch(
            f"{self._base}/{table}",
            headers=headers,
            params=filters,
            json=patch,
        )
        response.raise_for_status()


_client: SupabaseClient | None = None


def get_storage() -> SupabaseClient | None:
    """The configured client, or None when running fully in-process.

    Returning None rather than raising is deliberate: the test suite and local
    development run without Supabase and must keep working, exactly as they did
    when the key store was memory-only. `Settings.validate_production` is what
    makes the absence fatal where it actually matters.
    """
    global _client
    settings = get_settings()
    if not settings.supabase_url or not settings.supabase_service_role_key:
        return None
    if _client is None:
        _client = SupabaseClient(
            settings.supabase_url, settings.supabase_service_role_key
        )
    return _client


async def close_storage() -> None:
    global _client
    if _client is not None:
        await _client.close()
        _client = None
