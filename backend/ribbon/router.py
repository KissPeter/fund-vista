"""Thin HTTP glue for ``/v1/ribbon``.

Render, import and result serving mirror the wordmark module. Geometry stays
in ``backend.ribbon``; this file only validates, caches, stores, rate-limits
and maps errors to the shared ``{"error": {"code", "message"}}`` envelope.
The CPU-bound walk runs in ``asyncio.to_thread`` with cancel checkpoints.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse

from backend.cancel import (
    ClientCancelled,
    check_cancelled,
    log_and_499,
    start_disconnect_watcher,
)
from backend.penplot import imaging, svgmeta
from backend.penplot.errors import ErrorCode, PenPlotError
from backend.penplot.public_result import RESULT_RESPONSES, result_response
from backend.penplot.router import get_settings, require_rate_limit, resolve_public_base
from backend.penplot.router import store as penplot_store
from backend.ribbon.cache import (
    KEY_PREFIX,
    cache_get,
    cache_get_many,
    cache_set_many,
    ribbon_cache_key,
)
from backend.ribbon.geometry import geometry_source_version
from backend.ribbon.render import render_ribbon
from backend.ribbon.schemas import ImportResponse, RenderRequest, RenderResponse

log = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/ribbon", tags=["ribbon-v1"])


def _error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status, content={"error": {"code": code, "message": message}}
    )


def _render_keys(body: RenderRequest) -> tuple[str, str]:
    """SVG and metadata keys: request fields, geometry version and provenance salt."""
    parts = (
        f"seed={body.seed}",
        f"palette={body.palette}",
        f"strands={body.strands}",
        f"tries={body.tries}",
        f"pen_tip_mm={body.pen_tip_mm}",
        f"copies_per_strand={body.copies_per_strand}",
        f"offset_mm={body.offset_mm}",
        f"crossings={int(body.crossings)}",
        f"v={geometry_source_version()}",
        f"salt={svgmeta.salt(get_settings())}",
    )
    return ribbon_cache_key("svg", *parts), ribbon_cache_key("meta", *parts)


async def _load_cached_render(
    svg_key: str, meta_key: str
) -> tuple[str, dict[str, int], list[str]] | None:
    """Both entries are required; a partial cache entry counts as a miss."""
    found = await cache_get_many([svg_key, meta_key])
    svg_text, meta_json = found.get(svg_key), found.get(meta_key)
    if svg_text is None or meta_json is None:
        return None
    try:
        meta = json.loads(meta_json)
        return svg_text, meta["path_counts"], meta["warnings"]
    except (ValueError, KeyError, TypeError):
        return None


async def _store_render(
    svg_key: str, meta_key: str, svg_text: str,
    path_counts: dict[str, int], warnings: list[str],
) -> None:
    """Store the SVG and its metadata sidecar in one pipelined write."""
    await cache_set_many({
        svg_key: svg_text,
        meta_key: json.dumps({"path_counts": path_counts, "warnings": warnings}),
    })


async def _render_uncached(
    body: RenderRequest, request: Request | None, endpoint: str, started: float,
) -> tuple[str, dict[str, int], list[str]]:
    """Build off the event loop; poll disconnect from inside the walk."""
    stop = threading.Event()
    watch = start_disconnect_watcher(request, stop)
    watcher = asyncio.create_task(watch())
    try:
        return await asyncio.to_thread(render_ribbon, body, stop.is_set)
    except ClientCancelled as exc:
        raise log_and_499(
            endpoint=endpoint, stage=exc.stage or "walk",
            request=request, started_mono=started,
        ) from exc
    except PenPlotError:
        raise
    except Exception as exc:
        log.exception("ribbon.render failed seed=%s", body.seed)
        raise PenPlotError(
            status=500, code=ErrorCode.PROCESSING_FAILED,
            message=f"Ribbon render failed: {exc}",
        ) from exc
    finally:
        stop.set()
        watcher.cancel()


async def _render_or_cached(
    body: RenderRequest, request: Request | None, endpoint: str,
    started: float, warnings: list[str],
) -> tuple[str, dict[str, int], list[str], bool]:
    """Shared render/import body. Returns (svg, counts, build_warnings, cache_hit)."""
    svg_key, meta_key = _render_keys(body)
    cached = await _load_cached_render(svg_key, meta_key)
    if cached is not None:
        svg_text, path_counts, build_warnings = cached
        warnings.extend(build_warnings)
        return svg_text, path_counts, build_warnings, True

    await check_cancelled(request, endpoint=endpoint, stage="validation", started_mono=started)
    await check_cancelled(request, endpoint=endpoint, stage="pre_build", started_mono=started)
    svg_text, path_counts, build_warnings = await _render_uncached(
        body, request, endpoint, started,
    )
    await check_cancelled(request, endpoint=endpoint, stage="svg_build", started_mono=started)
    warnings.extend(build_warnings)
    await _store_render(svg_key, meta_key, svg_text, path_counts, build_warnings)
    return svg_text, path_counts, build_warnings, False


async def render_document(
    body: RenderRequest, request: Request | None, endpoint: str, started: float
) -> dict[str, object]:
    """Cache-aware build used by fulfillment when the stored design is gone."""
    warnings = body.warnings()
    svg_text, path_counts, build_warnings, cache_hit = await _render_or_cached(
        body, request, endpoint, started, warnings,
    )
    return {
        "svg_text": svg_text,
        "path_counts": path_counts,
        "warnings": warnings,
        "cache_hit": cache_hit,
        "build_warnings": build_warnings,
    }


@router.post("/render", response_model=RenderResponse,
              dependencies=[Depends(require_rate_limit)])
async def render(body: RenderRequest, request: Request) -> RenderResponse:
    """Render the ribbon draft and return its cached result URL."""
    endpoint = "/v1/ribbon/render"
    started = time.monotonic()
    warnings = body.warnings()
    svg_text, path_counts, _build_warnings, cache_hit = await _render_or_cached(
        body, request, endpoint, started, warnings,
    )
    del svg_text
    svg_key, _ = _render_keys(body)
    token = svg_key.rsplit(":", 1)[-1]
    base = resolve_public_base(request)
    log.info("ribbon.render seed=%s palette=%s cache_hit=%s",
             body.seed, body.palette, cache_hit)
    return RenderResponse(
        seed=body.seed, palette=body.palette, strands=body.strands,
        tries=body.tries, geometry_version=geometry_source_version(),
        path_counts=path_counts, svg_url=f"{base}/v1/ribbon/results/{token}",
        warnings=warnings, cache_hit=cache_hit,
    )


@router.post("/import", response_model=ImportResponse,
              dependencies=[Depends(require_rate_limit)])
async def import_ribbon(body: RenderRequest, request: Request) -> ImportResponse | JSONResponse:
    """Render and register the same SVG the draft preview uses."""
    endpoint = "/v1/ribbon/import"
    started = time.monotonic()
    warnings = body.warnings()
    svg_text, path_counts, _build_warnings, _cache_hit = await _render_or_cached(
        body, request, endpoint, started, warnings,
    )
    try:
        imaging.parse_svg_vectors(svg_text.encode("utf-8"))
    except PenPlotError as exc:
        return _error(exc.status, exc.code, exc.message)
    image_id = penplot_store.put_image_bytes(svg_text.encode("utf-8"), "svg")
    log.info("ribbon.import seed=%s image=%s", body.seed, image_id[:12])
    return ImportResponse(
        image_id=image_id, seed=body.seed, palette=body.palette,
        strands=body.strands, path_counts=path_counts, warnings=warnings,
    )


@router.get("/results/{token}", dependencies=[Depends(require_rate_limit)], responses=RESULT_RESPONSES)
async def get_result(token: str) -> Response:
    """Serve a cached draft: PNG publicly, SVG only on the internal instance."""
    lowered = token.lower()
    if len(lowered) != 40 or any(c not in "0123456789abcdef" for c in lowered):
        return _error(404, "result_not_found", "Unknown ribbon result.")
    svg_text = await cache_get(f"{KEY_PREFIX}:svg:{lowered}")
    if svg_text is None:
        return _error(
            404, "result_not_found",
            "Ribbon result expired or unknown - re-run POST /v1/ribbon/render.",
        )
    return await result_response(svg_text, get_settings())
