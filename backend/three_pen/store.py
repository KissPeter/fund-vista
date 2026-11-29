"""Cache and committed sidecars for three-pen designs."""

from __future__ import annotations

import json

from backend.cachelib import RedisCache
from backend.three_pen.config import settings

KEY_PREFIX = "fund-vista:three-pen:v1"
_cache = RedisCache(KEY_PREFIX, lambda: settings, "three_pen")


def configure_three_pen_redis(client) -> None:
    """Inject the shared Redis client (None = memory fallback)."""
    _cache.configure(client)


def cache_key(kind: str, *parts: str) -> str:
    return _cache.key(kind, *parts)


async def cache_get(key: str) -> str | None:
    return await _cache.get(key)


async def cache_get_many(keys: list[str]) -> dict[str, str]:
    return await _cache.get_many(keys)


async def cache_set(key: str, value: str, ttl_s: int | None = None) -> bool:
    return await _cache.set(key, value, ttl_s)


async def cache_set_many(items: dict[str, str], ttl_s: int | None = None) -> int:
    return await _cache.set_many(items, ttl_s)


def sheet_key(token: str) -> str:
    return cache_key("sheet", token)


def sidecar_key(design_id: str) -> str:
    return cache_key("sidecar", design_id)


async def put_sheet(token: str, svg_text: str) -> None:
    await cache_set(sheet_key(token), svg_text)


async def get_sheet(token: str) -> str | None:
    return await cache_get(sheet_key(token))


async def put_sidecar(design_id: str, payload: dict) -> None:
    # Committed bodies are needed through fulfillment; keep longer than render cache.
    await cache_set(sidecar_key(design_id), json.dumps(payload, sort_keys=True), 90 * 24 * 3600)


async def get_sidecar(design_id: str) -> dict | None:
    raw = await cache_get(sidecar_key(design_id))
    if raw is None:
        return None
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None
