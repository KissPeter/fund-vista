"""Ribbon HTTP contract over the real hermetic uvicorn socket."""

from __future__ import annotations

import re
import socket
import threading
import time

import httpx
import pytest
import uvicorn

from backend.penplot.config import Settings
from backend.ribbon import router as ribbon_router
from backend.ribbon.schemas import RenderRequest

HEX64 = re.compile(r"^[0-9a-f]{64}$")


def test_render_keys_include_the_ownership_salt(monkeypatch):
    """A provenance change MUST invalidate cached drafts; identical settings MUST NOT."""
    body = RenderRequest(seed=991006)

    def keys_for(creator: str) -> tuple[str, str]:
        settings = Settings(svg_creator=creator)
        monkeypatch.setattr(ribbon_router, "get_settings", lambda: settings)
        return ribbon_router._render_keys(body)

    first = keys_for("Owner A")
    assert first == keys_for("Owner A")
    other = keys_for("Owner B")
    assert first != other
    assert first[0] != other[0] and first[1] != other[1]


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture(scope="module")
def live():
    """In-process uvicorn on a socket, so monkeypatches reach the handler."""
    from backend.main import app as full_app

    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(
        full_app, host="127.0.0.1", port=port, log_level="warning",
    ))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    deadline = time.time() + 30.0
    with httpx.Client(timeout=2.0) as probe:
        while time.time() < deadline:
            try:
                if probe.get(f"{base}/healthz").status_code == 200:
                    break
            except httpx.ConnectError:
                pass
            time.sleep(0.25)
        else:
            raise RuntimeError("ribbon test server never became healthy")
    with httpx.Client(base_url=base, timeout=60.0) as client:
        yield client
    server.should_exit = True
    thread.join(timeout=10)


def test_render_is_cached_and_result_is_byte_identical(http_client):
    body = {"seed": 991001, "palette": "rainbow", "strands": 8, "tries": 2}
    first = http_client.post("/v1/ribbon/render", json=body)
    assert first.status_code == 200, first.text
    data = first.json()
    assert data["cache_hit"] is False
    assert re.fullmatch(r"[0-9a-f]{12}", data["geometry_version"])
    assert set(data["path_counts"]) == {"strands", "moves", "samples"}
    assert data["path_counts"]["strands"] == 8

    second = http_client.post("/v1/ribbon/render", json=body)
    assert second.status_code == 200, second.text
    assert second.json()["cache_hit"] is True
    assert data["svg_url"] == second.json()["svg_url"]

    first_svg = http_client.get(data["svg_url"])
    second_svg = http_client.get(second.json()["svg_url"])
    assert first_svg.status_code == 200 and second_svg.status_code == 200
    assert first_svg.text == second_svg.text
    assert first_svg.text.startswith("<svg")


def test_stabilo_pins_strands_and_warning_is_stable(http_client):
    body = {"seed": 991002, "strands": 9}
    resp = http_client.post("/v1/ribbon/render", json=body)
    assert resp.status_code == 200, resp.text
    assert resp.json()["strands"] == 6
    assert resp.json()["warnings"] == ["palette_strands_fixed"]
    assert resp.json()["cache_hit"] is False

    # A cache hit must report the request-level warning exactly once.
    again = http_client.post("/v1/ribbon/render", json=body)
    assert again.status_code == 200, again.text
    assert again.json()["cache_hit"] is True
    assert again.json()["warnings"] == ["palette_strands_fixed"]


def test_results_rejects_unknown_token(http_client):
    resp = http_client.get(f"/v1/ribbon/results/{'0' * 40}")
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "result_not_found"


def test_import_registers_a_sixty_four_hex_image_id(http_client):
    resp = http_client.post("/v1/ribbon/import", json={"seed": 991003, "tries": 2})
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert HEX64.fullmatch(data["image_id"])
    assert data["strands"] == 6
    assert "svg_url" not in data


def test_invalid_body_uses_the_error_envelope(http_client):
    resp = http_client.post("/v1/ribbon/render", json={"seed": 991004, "nope": 1})
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "invalid_params"
    assert set(resp.json()["error"]) == {"code", "message"}


def test_build_failure_maps_to_processing_failed(live, monkeypatch):
    """A real POST surfaces the shared error envelope, not a 500 traceback."""
    def boom(_body, _cancel=None):
        raise RuntimeError("walk exploded")

    monkeypatch.setattr(ribbon_router, "render_ribbon", boom)
    resp = live.post("/v1/ribbon/render", json={"seed": 991005})
    assert resp.status_code == 500, resp.text
    assert resp.json()["error"]["code"] == "processing_failed"
    assert set(resp.json()["error"]) == {"code", "message"}
