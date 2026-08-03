"""Response cache — where the margin lives (§2.4).

Every calculation is a pure function of its inputs, which became strictly true
once `reference_date` stopped defaulting to `date.today()` inside the services
(bloker B1). So caching is not an approximation here; a hit returns exactly what
a recomputation would.

Two TTLs, because two kinds of answer:

* **static** — Human Design, Gene Keys, BaZi, Matrix, natal positions. These
  never change for a given birth moment. Cached for 30 days.
* **dated** — Dasha, Sade Sati, Personal Year, the Matrix decade. These move
  with `reference_date`, so they expire at the next UTC midnight.

The key includes `ENGINE_VERSION`: ship an algorithm change and every stale
entry is orphaned rather than served.
"""

from __future__ import annotations

import hashlib
import json
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from eldermind_core import ENGINE_VERSION

from app.config import get_settings

#: Systems whose output depends on the reference date. "transits" is not one of
#: the eight natal systems, but it is the most date-dependent thing here — a
#: scan started "today" means something different tomorrow — so it shares the
#: rule rather than inventing a second one.
DATE_DEPENDENT_SYSTEMS = frozenset({"vedic", "numerology", "matrix", "transits"})


def seconds_until_utc_midnight() -> int:
    """TTL for date-dependent entries, so they turn over with the day."""
    now = datetime.now(timezone.utc)
    tomorrow = (now + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return max(60, int((tomorrow - now).total_seconds()))


def build_key(namespace: str, payload: dict[str, Any]) -> str:
    """Hash the inputs into an opaque key.

    SHA-256 of the canonical JSON, so the key carries no birth date, no name and
    no coordinates. That is deliberate (§7.2): the cache is anonymous, and an
    attacker with the keyspace learns nothing about who was computed.
    """
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return f"eldermind:{ENGINE_VERSION}:{namespace}:{digest}"


class Cache:
    """Redis when configured, an in-process dict otherwise.

    The in-process fallback keeps the whole API testable and runnable on a
    laptop without Redis. It is explicitly not production-grade — quota counting
    needs shared state across workers, which is why `Settings.validate_production`
    refuses to start without Redis.
    """

    def __init__(self) -> None:
        settings = get_settings()
        self._local: dict[str, tuple[float, str]] = {}
        self._redis = None
        if settings.use_redis:
            import redis.asyncio as redis  # imported lazily: optional dependency

            self._redis = redis.from_url(settings.redis_url, decode_responses=True)

    async def get(self, key: str) -> dict[str, Any] | None:
        if self._redis is not None:
            raw = await self._redis.get(key)
            return json.loads(raw) if raw else None

        entry = self._local.get(key)
        if entry is None:
            return None
        expires_at, raw = entry
        if expires_at < time.monotonic():
            self._local.pop(key, None)
            return None
        return json.loads(raw)

    async def set(self, key: str, value: dict[str, Any], ttl_seconds: int) -> None:
        raw = json.dumps(value, ensure_ascii=False, default=str)
        if self._redis is not None:
            await self._redis.set(key, raw, ex=ttl_seconds)
            return
        self._local[key] = (time.monotonic() + ttl_seconds, raw)

    async def close(self) -> None:
        if self._redis is not None:
            await self._redis.aclose()

    def ttl_for(self, systems: list[str]) -> int:
        """Shortest applicable TTL: one dated system dates the whole entry."""
        settings = get_settings()
        if DATE_DEPENDENT_SYSTEMS.intersection(systems):
            return min(seconds_until_utc_midnight(), settings.cache_ttl_dated_seconds)
        return settings.cache_ttl_static_seconds


_cache: Cache | None = None


def get_cache() -> Cache:
    global _cache
    if _cache is None:
        _cache = Cache()
    return _cache


def reset_cache() -> None:
    """Drop the singleton. For tests."""
    global _cache
    _cache = None
