"""One-composer sheet contract for three-pen previews and order files."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import re
import socket
import tempfile
import threading
import time
from pathlib import Path

os.environ.setdefault("PENPLOT_DATA_DIR", tempfile.mkdtemp(prefix="penplot-three-pen-sheet-"))
os.environ.setdefault("PENPIXEL_HMAC_SECRET", "test-penpixel-hmac-secret-0123456789abcdef")
os.environ["REDIS_CLOUD_URL"] = "redis://127.0.0.1:1/0"
os.environ["DISABLE_RATELIMIT"] = "True"

import httpx
import pytest
import uvicorn

from backend.penplot.schemas import ComposeLayout, ComposeSheetRequest
from backend.three_pen import compose
from backend.three_pen.render import render_svgs
from backend.three_pen.schemas import ThreePenDesignRequest
from backend.three_pen.store import configure_three_pen_redis, put_sheet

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

THREE_PEN_ORDER_SHEET_SHA256 = "21a2f15daed0bb995fd5322bca41cf19a1372d3af44b82eaa6625d86dc29db3a"
ORDER_SVG = (Path(__file__).parent / "fixtures" / "three-pen-order.svg").read_text(encoding="utf-8")
MAX_SVG_BYTES = 8 * 1024 * 1024
MARKERS = ('data-kp-frame="1"',)
ART_ATTRS = ("data-kp-art-dx", "data-kp-art-dy", "data-kp-art-scale", "data-kp-art-overlap")


def _body(**overrides):
    return ThreePenDesignRequest(**{**BOOT_BODY, **overrides})


def _order_svg(svg_text: str) -> str:
    return compose.compose_order_sheet(svg_text, max_svg_bytes=MAX_SVG_BYTES)


def _preview_svg(svg_text: str) -> str:
    return compose.compose_preview_sheet(svg_text, pen="blue", max_svg_bytes=MAX_SVG_BYTES)


def _art_paths(svg: str) -> list[str]:
    return re.findall(r'<path d="([^"]+)"/>', svg)


def _root(svg: str) -> dict[str, str]:
    tag = re.match(r"<svg[^>]*>", svg).group(0)
    return dict(re.findall(r'([\w:-]+)="([^"]*)"', tag))


def _embedded_svg(sheet: str) -> str:
    encoded = re.search(r'href="data:image/svg\+xml;base64,([^"]+)"', sheet).group(1)
    return base64.b64decode(encoded).decode("utf-8")


def test_preview_and_order_use_one_composer_with_only_artwork_and_ink_differing(monkeypatch):
    _, _, preview_svg, plot_svg = render_svgs(_body())
    recorded = []

    def spy(body: ComposeSheetRequest, *, max_svg_bytes: int):
        recorded.append((body.model_dump(mode="json"), max_svg_bytes))
        return "<svg/>"

    monkeypatch.setattr(compose, "compose_sheet_svg", spy)
    compose.compose_preview_sheet(preview_svg, pen="blue", max_svg_bytes=MAX_SVG_BYTES)
    compose.compose_order_sheet(plot_svg, max_svg_bytes=MAX_SVG_BYTES)

    assert len(recorded) == 2
    first, second = (item[0] for item in recorded)
    assert all(item[1] == MAX_SVG_BYTES for item in recorded)
    assert first["artwork"] == "image" and first["ink_hex"] == "#2456a6"
    assert second["artwork"] == "inline" and second["ink_hex"] == "#000000"
    for key in set(first) - {"artwork", "ink_hex", "svg"}:
        assert first[key] == second[key], key
    assert first["layout"] == ComposeLayout(**compose.COMPOSE_LAYOUT).model_dump(mode="json")
    assert first["lines"] == compose.COMPOSE_LINES == []
    assert first["context_table"] == compose.COMPOSE_CONTEXT_TABLE
    assert _art_paths(first["svg"]) == _art_paths(second["svg"])
    assert first["svg"] != second["svg"]  # only the mapped ink strokes differ


def test_preview_and_order_sheets_share_path_data_and_placement():
    preview_svg = render_svgs(_body())[2]
    preview_sheet = _preview_svg(preview_svg)
    embedded = _embedded_svg(preview_sheet)
    assert _art_paths(embedded) == _art_paths(ORDER_SVG)

    preview_root, order_root = _root(preview_sheet), _root(ORDER_SVG)
    for key in ("width", "height", "viewBox"):
        assert preview_root[key] == order_root[key], key
    for key in ART_ATTRS:
        if key in preview_root or key in order_root:
            assert preview_root.get(key) == order_root.get(key), key

    image = re.search(r"<image[^>]*>", preview_sheet).group(0)
    transform = re.search(r'transform="matrix\(([^)]+)\)"', ORDER_SVG).group(1)
    scale_x, skew_x, skew_y, scale_y, tx, ty = transform.split()
    box_x = float(re.search(r'\bx="([\d.]+)"', image).group(1))
    box_y = float(re.search(r'\by="([\d.]+)"', image).group(1))
    box_w = float(re.search(r'\bwidth="([\d.]+)"', image).group(1))
    assert float(scale_x) == pytest.approx(box_w / 210.0, abs=1e-5)
    assert float(skew_x) == float(skew_y) == 0.0
    assert float(scale_y) == pytest.approx(float(scale_x), abs=1e-6)
    assert float(tx) == pytest.approx(box_x, abs=0.01)
    assert float(ty) == pytest.approx(box_y, abs=0.01)


def test_order_answer_has_no_image_or_text_and_keeps_markers():
    preview_sheet = _preview_svg(render_svgs(_body())[2])
    assert "<image" not in ORDER_SVG
    assert "<text" not in ORDER_SVG
    for sheet in (preview_sheet, ORDER_SVG):
        for marker in MARKERS:
            assert marker in sheet


def test_order_answer_sha256_is_pinned():
    assert re.fullmatch(r"[0-9a-f]{64}", THREE_PEN_ORDER_SHEET_SHA256)
    assert hashlib.sha256(ORDER_SVG.encode("utf-8")).hexdigest() == THREE_PEN_ORDER_SHEET_SHA256
    canonical = _order_svg(render_svgs(_body())[3])
    assert canonical.encode("utf-8") == ORDER_SVG.encode("utf-8")


def test_changed_seed_changes_sheet_and_replay_restores_bytes():
    changed = render_svgs(_body(seed=418))[3]
    assert _order_svg(changed).encode("utf-8") != ORDER_SVG.encode("utf-8")
    replayed = render_svgs(_body())[3]
    assert _order_svg(replayed).encode("utf-8") == ORDER_SVG.encode("utf-8")


def _real_app():
    """Import the shipped app exactly as production does, with no shim."""
    from backend.main import app

    return app


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture
def sheet_client():
    """In-process uvicorn on loopback; no TestClient and no external host."""
    configure_three_pen_redis(None)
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
            raise RuntimeError("three-pen sheet test server never became healthy")
    try:
        with httpx.Client(base_url=base, timeout=30.0, transport=httpx.HTTPTransport()) as client:
            yield client
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def test_order_storage_uses_the_backend_answer_byte_for_byte(sheet_client):
    payload = compose.canonical_compose_payload(render_svgs(_body())[3])
    payload["artwork"] = "inline"
    payload["ink_hex"] = "#000000"
    composed = sheet_client.post("/v1/compose-sheet", json=payload)
    assert composed.status_code == 200, composed.text
    assert composed.content == ORDER_SVG.encode("utf-8")

    token = "c" * 40
    asyncio.run(put_sheet(token, composed.text))
    response = sheet_client.get(f"/v1/three-pen/sheets/{token}")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("image/svg+xml")
    assert response.content == composed.content
    assert hashlib.sha256(response.content).hexdigest() == THREE_PEN_ORDER_SHEET_SHA256
