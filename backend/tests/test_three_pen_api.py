"""Three-pen HTTP API contract over real loopback HTTP (never TestClient)."""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import random
import re
import socket
import tempfile
import threading
import time

os.environ.setdefault("PENPLOT_DATA_DIR", tempfile.mkdtemp(prefix="penplot-three-pen-api-"))
os.environ["REDIS_CLOUD_URL"] = "redis://127.0.0.1:1/0"
os.environ["DISABLE_RATELIMIT"] = "True"

from backend.tests.helpers import TEST_HMAC_SECRET

import httpx
import pytest
import uvicorn

from backend.penplot import router as penplot_router
from backend.penplot.ratelimit import RateLimiter
from backend.three_pen import geometry, router as three_pen_router
from backend.three_pen.config import MARGIN_MM, SHEET_H_MM, SHEET_W_MM
from backend.three_pen.render import render_svgs
from backend.three_pen.schemas import ThreePenDesignRequest
from backend.three_pen.store import configure_three_pen_redis, sheet_key
from backend.three_pen import store as three_pen_store

BOOT_BODY = {
    "seed": 417,
    "paper": "white",
    "pen": "blue",
    "nodes": 24,
    "square_mm": 18,
    "links": 6,
    "circles_pct": 60,
    "nested_pct": 40,
    "right_angle": True,
    "marks": True,
}
DESIGN_URL = "/v1/three-pen/design"
COMMITTED_KEYS = {
    "design_id", "body", "geometry_version", "layer_inks", "plot_svg_sha256",
    "plot_svg", "compose_body", "sheet_url", "preview_url", "layout_key",
}
SECRET_ERROR_TEXT = "SECRET-RAW-BACKEND-THREE-PEN"
CANONICAL_PLOT_SHA256 = "6cf98590512db432a8347507ffc7d62c26f86744d66598784bc49510bcfc6ece"


def _real_app():
    """Import the shipped app exactly as production does, with no shim."""
    from backend.main import app

    return app


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_backend_main_imports_and_registers_three_pen_route():
    module = importlib.import_module("backend.main")
    routes = {(route.path, tuple(sorted(getattr(route, "methods", ())))) for route in module.app.routes}
    assert ("/v1/three-pen/design", ("POST",)) in routes
    assert ("/v1/three-pen/sheets/{token}", ("GET",)) in routes
    assert ("/v1/three-pen/designs/{design_id}", ("GET",)) in routes


@pytest.fixture(scope="module")
def three_pen_live_client():
    """In-process uvicorn on a free loopback port with the real app."""
    original_settings = None
    server = None
    thread = None
    try:
        configure_three_pen_redis(None)
        # The router snapshots Settings() at import; set the signing secret on the
        # live settings object so this fixture works regardless of collection order.
        original_settings = penplot_router._settings
        penplot_router._settings = original_settings.model_copy(
            update={"hmac_secret": TEST_HMAC_SECRET}
        )
        port = _free_port()
        server = uvicorn.Server(
            uvicorn.Config(_real_app(), host="127.0.0.1", port=port, log_level="warning")
        )
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{port}"
        deadline = time.time() + 30.0
        # Explicit real transport: mock mode must not intercept loopback probes.
        with httpx.Client(timeout=2.0, transport=httpx.HTTPTransport()) as probe:
            while time.time() < deadline:
                try:
                    if probe.get(f"{base}/healthz").status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                time.sleep(0.25)
            else:
                raise RuntimeError("three-pen API test server never became healthy")
        with httpx.Client(base_url=base, timeout=60.0, transport=httpx.HTTPTransport()) as client:
            yield client
    finally:
        try:
            if server is not None:
                server.should_exit = True
            if thread is not None and thread.is_alive():
                thread.join(timeout=10)
        finally:
            if original_settings is not None:
                penplot_router._settings = original_settings


def _design(client, **overrides):
    return client.post(DESIGN_URL, json={**BOOT_BODY, **overrides})


def _short_placement(monkeypatch):
    inset = BOOT_BODY["square_mm"] * 0.71
    x0, x1 = MARGIN_MM + inset, SHEET_W_MM - MARGIN_MM - inset
    y0, y1 = MARGIN_MM + inset, SHEET_H_MM - MARGIN_MM - inset
    grid = [(((i % 4) + 0.5) / 4, ((i // 4) + 0.5) / 3) for i in range(11)]

    class _PlacementRandom(random.Random):
        def __init__(self, seed):
            super().__init__(seed)
            self.pairs = 0
            self.pending_y = False

        def random(self):
            if self.pairs >= 20000:
                # Later geometry uses the same Random for randrange(); its
                # rejection sampler needs ordinary [0, 1) values.
                return super().random()
            u, v = grid[self.pairs] if self.pairs < len(grid) else grid[0]
            value = v if self.pending_y else u
            if self.pending_y:
                self.pairs += 1
            self.pending_y = not self.pending_y
            if self.pending_y:
                return x0 + (x1 - x0) * value
            return y0 + (y1 - y0) * value

    fake = _PlacementRandom(BOOT_BODY["seed"])
    real_dist = geometry.math.dist
    comparisons = 0

    def counted_dist(a, b):
        nonlocal comparisons
        comparisons += 1
        return real_dist(a, b) if comparisons <= 55 else 0.0

    monkeypatch.setattr(geometry.random, "Random", lambda seed: fake)
    monkeypatch.setattr(geometry.math, "dist", counted_dist)
    return fake


def test_design_makes_one_render_and_returns_the_contract_keys(three_pen_live_client):
    configure_three_pen_redis(None)
    response = _design(three_pen_live_client)
    assert response.status_code == 200, response.text
    result = response.json()
    assert set(result) == {
        "seed", "paper", "pen", "geometry_version", "layer_inks", "warnings",
        "placed", "sheet_url", "design", "preview_url", "layout_key", "cache_hit",
    }
    assert result["cache_hit"] is False
    assert result["seed"] == 417
    assert result["paper"] == "white"
    assert result["pen"] == "blue"
    assert re.fullmatch(r"[0-9a-f]{12}", result["geometry_version"])
    assert re.search(r"/v1/three-pen/sheets/[0-9a-f]{40}$", result["sheet_url"])
    assert re.fullmatch(r"[0-9a-f]{64}", result["design"]["design_id"])
    assert re.fullmatch(r"[0-9a-f]{64}", result["design"]["sig"])
    assert isinstance(result["design"]["exp"], int)
    assert result["warnings"] == []
    assert result["placed"] == 24
    assert result["layer_inks"] == {
        "three-pen-blue": "blue", "three-pen-pink": "red", "three-pen-orange": "green"
    }


def test_design_cache_hit_replays_identical_contract(three_pen_live_client):
    configure_three_pen_redis(None)
    first = _design(three_pen_live_client)
    second = _design(three_pen_live_client)
    assert first.status_code == second.status_code == 200
    first_json, second_json = first.json(), second.json()
    assert first_json["cache_hit"] is False
    assert second_json["cache_hit"] is True
    # The committed contract is byte-stable; only the cache marker changes.
    assert json.dumps({k: v for k, v in first_json.items() if k != "cache_hit"}, sort_keys=True) == \
        json.dumps({k: v for k, v in second_json.items() if k != "cache_hit"}, sort_keys=True)


def test_design_cache_hit_does_not_refresh_sheet_ttl(three_pen_live_client):
    configure_three_pen_redis(None)
    first = _design(three_pen_live_client).json()
    token = first["sheet_url"].rsplit("/", 1)[-1]
    key = sheet_key(token)
    stored = three_pen_store._cache._memory[key]
    forced_expiry = time.time() + 1.0
    three_pen_store._cache._memory[key] = (forced_expiry, stored[1], stored[2])

    second = _design(three_pen_live_client)
    assert second.status_code == 200, second.text
    assert second.json()["cache_hit"] is True
    assert three_pen_store._cache._memory[key][0] == forced_expiry


def test_design_sidecar_read_requires_a_valid_token(three_pen_live_client):
    configure_three_pen_redis(None)
    result = _design(three_pen_live_client).json()
    token = result["design"]
    url = (
        f"/v1/three-pen/designs/{token['design_id']}"
        f"?exp={token['exp']}&sig={token['sig']}"
    )
    response = three_pen_live_client.get(url)
    assert response.status_code == 200, response.text
    sidecar = response.json()
    assert set(sidecar) == COMMITTED_KEYS
    assert sidecar["design_id"] == token["design_id"]
    assert sidecar["body"] == BOOT_BODY
    assert sidecar["geometry_version"] == result["geometry_version"]
    assert sidecar["layer_inks"] == result["layer_inks"]
    assert sidecar["plot_svg_sha256"] == CANONICAL_PLOT_SHA256
    assert hashlib.sha256(sidecar["plot_svg"].encode("utf-8")).hexdigest() == CANONICAL_PLOT_SHA256
    canonical_plot = render_svgs(ThreePenDesignRequest(**BOOT_BODY))[3]
    assert sidecar["plot_svg"].encode("utf-8") == canonical_plot.encode("utf-8")
    assert "<image" not in sidecar["plot_svg"]
    assert "<text" not in sidecar["plot_svg"]
    assert sidecar["compose_body"]["svg"] == sidecar["plot_svg"]
    assert sidecar["compose_body"]["preview"] == "svg"
    assert sidecar["compose_body"]["store"] is False
    assert "artwork" not in sidecar["compose_body"]
    assert "ink_hex" not in sidecar["compose_body"]
    assert result["sheet_url"] in sidecar["sheet_url"]
    assert sidecar["preview_url"] == result["preview_url"]
    assert sidecar["layout_key"] == result["layout_key"]

    bad_sig = ("0" if token["sig"][0] != "0" else "1") + token["sig"][1:]
    denied = three_pen_live_client.get(
        f"/v1/three-pen/designs/{token['design_id']}?exp={token['exp']}&sig={bad_sig}"
    )
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "token_invalid"
    assert denied.json()["error"]["message"] == "Invalid design token."
    assert "plot_svg" not in denied.text


def test_design_rejects_non_ascii_signature_without_internal_detail(
    three_pen_live_client,
):
    configure_three_pen_redis(None)
    denied = three_pen_live_client.get(
        "/v1/three-pen/designs/"
        "6cf98590512db432a8347507ffc7d62c26f86744d66598784bc49510bcfc6ece",
        params={"exp": 1, "sig": "0" * 63 + "\u0080"},
    )
    assert denied.status_code == 403
    assert denied.json() == {
        "error": {"code": "token_invalid", "message": "Invalid design token."}
    }
    assert "non-ASCII" not in denied.text
    assert "compare_digest" not in denied.text


def test_sheet_endpoint_serves_only_valid_token_bytes(three_pen_live_client):
    configure_three_pen_redis(None)
    result = _design(three_pen_live_client).json()
    token = result["sheet_url"].rsplit("/", 1)[-1]
    good = three_pen_live_client.get(f"/v1/three-pen/sheets/{token}")
    assert good.status_code == 200
    assert good.headers["content-type"].startswith("image/svg+xml")
    assert good.content.startswith(b"<svg")
    # design.sheet_url is the preview sheet; only the committed inline order
    # answer is image-free and text-free (asserted in test_three_pen_sheet.py).

    missing = three_pen_live_client.get(f"/v1/three-pen/sheets/{'f' * 40}")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "result_not_found"
    assert "<svg" not in missing.text


def test_design_warns_nodes_short_without_failing(three_pen_live_client, monkeypatch):
    configure_three_pen_redis(None)
    fake = _short_placement(monkeypatch)
    response = _design(three_pen_live_client)
    assert response.status_code == 200, response.text
    result = response.json()
    assert fake.pairs == 20000
    assert result["placed"] == 11
    assert result["warnings"] == ["three_pen_nodes_short"]
    assert re.search(r"/v1/three-pen/sheets/[0-9a-f]{40}$", result["sheet_url"])


def test_design_rejects_invalid_body_with_invalid_params_envelope(three_pen_live_client):
    invalid = [
        {**BOOT_BODY, "unknown": 1},
        {**BOOT_BODY, "paper": "electric-blue"},
        {**BOOT_BODY, "pen": "pink"},
        {**BOOT_BODY, "nodes": 11},
        {**BOOT_BODY, "seed": "417"},
    ]
    for body in invalid:
        response = three_pen_live_client.post(DESIGN_URL, json=body)
        assert response.status_code == 422, body
        assert response.json()["error"]["code"] == "invalid_params", body


def test_design_rate_limit_returns_429_rate_limited(three_pen_live_client, monkeypatch):
    configure_three_pen_redis(None)
    monkeypatch.setattr(
        penplot_router,
        "_settings",
        penplot_router._settings.model_copy(update={"disable_ratelimit": False}),
    )
    monkeypatch.setattr(penplot_router, "_limiter", RateLimiter(limit=1, window_s=60))
    assert _design(three_pen_live_client).status_code == 200
    limited = _design(three_pen_live_client)
    assert limited.status_code == 429
    assert limited.json()["error"]["code"] == "rate_limited"
    assert int(limited.headers["Retry-After"]) > 0


def test_design_maps_internal_failure_to_shared_error_envelope(three_pen_live_client, monkeypatch):
    configure_three_pen_redis(None)

    def boom(_body):
        raise RuntimeError(SECRET_ERROR_TEXT)

    monkeypatch.setattr(three_pen_router, "render_svgs", boom)
    response = _design(three_pen_live_client)
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "processing_failed"
    assert SECRET_ERROR_TEXT not in response.text
