"""Fund-vista tiny backend: the funds/Erste/FX proxy, restored.

This is the small backend the fund-vista frontend calls same-origin:
- /api      -> kh.hu (savings-investment calculator)
- /ersteapi -> erstemarket.hu (investment funds)
- /fxapi    -> frankfurter.app (exchange rates)

with a Redis-backed end-of-day cache, and the private GitHub issue agent
gateway mounted under a fixed UUID base path (docs/OpenAPI hidden).

The pen-pixel endpoints that were layered onto the old big backend live in
the pen-pixel-shop checkout; they are deliberately not restored here.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
from datetime import datetime, timedelta
from typing import Dict, Optional

import httpx
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from redis.asyncio import Redis
from redis.exceptions import RedisError

from backend.agent_gateway import BASE_PATH as agent_gateway_base_path, app as agent_gateway_app

UPSTREAMS: Dict[str, str] = {
    "api": "https://www.kh.hu",
    "ersteapi": "https://www.erstemarket.hu",
    "fxapi": "https://api.frankfurter.app",
}

CACHEABLE_METHODS = {"GET", "POST"}
REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")
CACHE_PREFIX = "fund-vista-proxy"

app = FastAPI(title="Fund Vista Proxy")
app.add_middleware(
    CORSMiddleware,
    allow_origins=os.getenv("CORS_ALLOW_ORIGINS", "http://localhost:8080").split(","),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

http_client = httpx.AsyncClient(timeout=httpx.Timeout(30.0))
redis_client: Optional[Redis] = None


def _ttl_until_end_of_day() -> int:
    now = datetime.now()
    tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(1, int((tomorrow - now).total_seconds()))


def _cache_key(prefix: str, path: str, query: str, method: str, body: bytes) -> str:
    body_hash = hashlib.sha256(body).hexdigest()
    return f"{CACHE_PREFIX}:{prefix}:{method}:{path}:{query}:{body_hash}"


def _response_headers(headers: httpx.Headers, cache_hit: bool = False) -> Dict[str, str]:
    out: Dict[str, str] = {}
    if "content-type" in headers:
        out["content-type"] = headers["content-type"]
    if "cache-control" in headers:
        out["cache-control"] = headers["cache-control"]
    out["x-cache"] = "HIT" if cache_hit else "MISS"
    return out


@app.on_event("startup")
async def _startup() -> None:
    # Redis is an optional accelerator: without it the proxy still works,
    # it just answers every request from the upstream.
    global redis_client
    try:
        redis_client = Redis.from_url(REDIS_URL, decode_responses=False)
        await redis_client.ping()
    except (RedisError, OSError) as exc:
        print(f"Redis unavailable, continuing without cache: {exc}")
        redis_client = None


@app.on_event("shutdown")
async def _shutdown() -> None:
    await http_client.aclose()
    if redis_client:
        await redis_client.aclose()


@app.get("/healthz")
async def health() -> Dict[str, str]:
    return {"status": "ok"}


# Private agent gateway: standalone sub-app mounted under a fixed UUID base
# path. Registered BEFORE the catch-all proxy below so /<uuid>/v1/... never
# reaches the upstream proxy. OpenAPI/Swagger/ReDoc are disabled on the
# sub-app, and Mount routes are omitted from this app's /openapi.json.
app.mount(agent_gateway_base_path, agent_gateway_app)


@app.api_route("/{prefix}/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def proxy(prefix: str, path: str, request: Request) -> Response:
    upstream = UPSTREAMS.get(prefix)
    if upstream is None:
        raise HTTPException(status_code=404, detail="Unknown upstream prefix")

    body = await request.body()
    method = request.method.upper()
    query = request.url.query
    target_url = f"{upstream}/{path}"

    cache_key = _cache_key(prefix, path, query, method, body)
    if redis_client and method in CACHEABLE_METHODS:
        try:
            cached = await redis_client.get(cache_key)
        except RedisError as exc:
            print(f"Redis cache read failed for {cache_key}: {exc}")
            cached = None
        if cached:
            try:
                payload = json.loads(cached)
                content = base64.b64decode(payload["body"], validate=True)
                return Response(
                    content=content,
                    status_code=payload["status"],
                    headers=payload["headers"] | {"x-cache": "HIT"},
                )
            except (ValueError, KeyError, TypeError) as exc:
                print(f"Corrupt cache entry for {cache_key}: {exc}")

    forward_headers = {
        key: value
        for key, value in request.headers.items()
        if key.lower() not in {"host", "content-length", "connection", "accept-encoding"}
    }

    try:
        upstream_response = await http_client.request(
            method=method,
            url=target_url,
            params=request.query_params,
            content=body if body else None,
            headers=forward_headers,
        )
    except httpx.RequestError as exc:
        raise HTTPException(status_code=502, detail=f"Upstream request failed: {exc}") from exc

    response_headers = _response_headers(upstream_response.headers, cache_hit=False)
    response = Response(
        content=upstream_response.content,
        status_code=upstream_response.status_code,
        headers=response_headers,
    )

    if redis_client and method in CACHEABLE_METHODS and upstream_response.status_code == 200:
        payload = {
            "status": upstream_response.status_code,
            "headers": _response_headers(upstream_response.headers, cache_hit=False),
            "body": base64.b64encode(upstream_response.content).decode("ascii"),
        }
        try:
            await redis_client.setex(cache_key, _ttl_until_end_of_day(), json.dumps(payload))
        except RedisError as exc:
            print(f"Redis cache write failed for {cache_key}: {exc}")

    return response
