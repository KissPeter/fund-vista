"""HTTP router for /v1/three-pen.

Rate limiting is applied once by the app-level `require_rate_limit` dependency
in `backend/main.py`; this router MUST NOT add a second limiter.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import JSONResponse

from backend.http import error_response
from backend.penplot import svgmeta
from backend.penplot.errors import ErrorCode
from backend.penplot.pipeline import convert_result_filename, run_convert
from backend.penplot.router import get_settings, resolve_public_base, store as penplot_store
from backend.penplot.schemas import ConvertParams
from backend.penplot import tokens as design_tokens
from backend.three_pen import store as three_pen_store
from backend.three_pen.compose import canonical_compose_payload, compose_preview_sheet, layout_key
from backend.three_pen.render import geometry_source_version, render_svgs
from backend.three_pen.schemas import (
    ThreePenCommittedDesign,
    ThreePenDesignRequest,
    ThreePenDesignResponse,
)

log = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/three-pen", tags=["three-pen-v1"])


def _error(status: int, code: str, message: str) -> JSONResponse:
    return error_response(status, code, message)


def _design_key(body: ThreePenDesignRequest) -> str:
    blob = json.dumps(body.model_dump(mode="json"), sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


async def _load_design(svg_key: str, meta_key: str) -> dict | None:
    found = await three_pen_store.cache_get_many([svg_key, meta_key])
    svg_text, meta_json = found.get(svg_key), found.get(meta_key)
    if not svg_text or not meta_json:
        return None
    try:
        meta = json.loads(meta_json)
    except ValueError:
        return None
    if not isinstance(meta, dict):
        return None
    meta["sheet_svg"] = svg_text
    return meta


async def _store_design(svg_key: str, meta_key: str, svg_text: str, meta: dict) -> None:
    await three_pen_store.cache_set_many(
        {svg_key: svg_text, meta_key: json.dumps(meta, sort_keys=True)},
    )


@router.post("/design", response_model=ThreePenDesignResponse)
async def create_design(body: ThreePenDesignRequest, request: Request) -> ThreePenDesignResponse | JSONResponse:
    settings = get_settings()
    if not settings.hmac_secret:
        return _error(503, ErrorCode.TOKEN_SIGNING_UNAVAILABLE, "Design-token signing is not configured.")

    try:
        g_version = geometry_source_version()
        salt = svgmeta.salt(settings)
        req_key = _design_key(body)
        svg_key = three_pen_store.cache_key("svg", req_key, g_version, salt)
        meta_key = three_pen_store.cache_key("meta", req_key, g_version, salt)
        cached = await _load_design(svg_key, meta_key)
        base = resolve_public_base(request)

        if cached is not None:
            token = str(cached["sheet_token"])
            # A cache hit MUST NOT extend the sheet TTL indefinitely.
            if await three_pen_store.get_sheet(token) is None:
                await three_pen_store.put_sheet(token, str(cached["sheet_svg"]))
            return ThreePenDesignResponse(
                seed=body.seed,
                paper="white",
                pen=body.pen,
                geometry_version=str(cached["geometry_version"]),
                layer_inks=cached["layer_inks"],
                warnings=list(cached.get("warnings", [])),
                placed=int(cached["placed"]),
                sheet_url=f"{base}/v1/three-pen/sheets/{token}",
                design=cached["design"],
                preview_url=str(cached["preview_url"]),
                layout_key=str(cached["layout_key"]),
                cache_hit=True,
            )

        geometry, layer_inks, preview_svg, plot_svg = await asyncio.to_thread(render_svgs, body)
        sheet_svg = await asyncio.to_thread(
            compose_preview_sheet, preview_svg, pen=body.pen, pens=[body.pen, body.secondary_pen, body.third_pen], max_svg_bytes=settings.max_upload_bytes,
        )
        token = hashlib.sha256(sheet_svg.encode("utf-8")).hexdigest()[:40]
        await three_pen_store.put_sheet(token, sheet_svg)

        image_id = penplot_store.put_image_bytes(plot_svg.encode("utf-8"), "svg")
        exp = int(time.time()) + settings.token_ttl_hours * 3600
        sig = design_tokens.sign_design_token(design_id=image_id, exp=exp, secret=settings.hmac_secret)

        # Hidden proof result: use convert pipeline for server-computed stats/sidecar.
        # Contour-only: vectors trace directly (~8 ms) instead of the raster
        # hatch path (~350 ms of GIL-bound Python); only stats/preview use it.
        convert_params = ConvertParams(layer_groups=True, methods=["contour"])
        filename = convert_result_filename(image_id, convert_params, True, settings)
        result = await asyncio.to_thread(
            run_convert,
            image_id=image_id,
            image_bytes=plot_svg.encode("utf-8"),
            is_vector=True,
            src_w=210.0,
            src_h=297.0,
            params=convert_params,
            settings=settings,
        )
        penplot_store.put_result(filename, result.svg_text)
        penplot_store.put_result_meta(
            filename,
            {
                "image_id": image_id,
                "stats": result.stats.model_dump(mode="json"),
                "warnings": result.warnings,
                "vpype_command": result.vpype_command,
            },
        )
        preview_url = f"{base}/v1/results/{filename}"
        sheet_url = f"{base}/v1/three-pen/sheets/{token}"
        key = layout_key(body)

        committed = {
            "design_id": image_id,
            "body": body.model_dump(mode="json"),
            "geometry_version": g_version,
            "layer_inks": layer_inks,
            "plot_svg_sha256": hashlib.sha256(plot_svg.encode("utf-8")).hexdigest(),
            "plot_svg": plot_svg,
            "compose_body": canonical_compose_payload(plot_svg),
            "sheet_url": sheet_url,
            "preview_url": preview_url,
            "layout_key": key,
        }
        await three_pen_store.put_sidecar(image_id, committed)

        meta = {
            "geometry_version": g_version,
            "layer_inks": layer_inks,
            "warnings": geometry.warnings,
            "placed": geometry.placed,
            "sheet_token": token,
            "design": {"design_id": image_id, "exp": exp, "sig": sig},
            "preview_url": preview_url,
            "layout_key": key,
        }
        await _store_design(svg_key, meta_key, sheet_svg, meta)

        log.info(
            "three_pen.design seed=%s pen=%s placed=%d token=%s",
            body.seed,
            body.pen,
            geometry.placed,
            token[:12],
        )
        return ThreePenDesignResponse(
            seed=body.seed,
            paper="white",
            pen=body.pen,
            geometry_version=g_version,
            layer_inks=layer_inks,
            warnings=geometry.warnings,
            placed=geometry.placed,
            sheet_url=sheet_url,
            design=meta["design"],
            preview_url=preview_url,
            layout_key=key,
            cache_hit=False,
        )
    except Exception:
        # Internal failures MUST use the shared envelope; exception text stays
        # in the server log and MUST NOT reach the buyer.
        log.exception("three_pen.design failed")
        return _error(500, ErrorCode.PROCESSING_FAILED, "Three-pen design failed.")


@router.get("/sheets/{token}", responses={200: {"content": {"image/svg+xml": {}}}})
async def get_sheet(token: str) -> Response:
    """The stored composed sheet SVG, byte for byte."""
    lowered = token.lower()
    if len(lowered) != 40 or any(c not in "0123456789abcdef" for c in lowered):
        return _error(404, "result_not_found", "Unknown three-pen sheet.")
    svg_text = await three_pen_store.get_sheet(lowered)
    if svg_text is None:
        return _error(404, "result_not_found", "Three-pen sheet expired or unknown.")
    return Response(content=svg_text, media_type="image/svg+xml", headers={"X-Content-Type-Options": "nosniff"})


@router.get("/designs/{design_id}", response_model=ThreePenCommittedDesign)
async def get_design(
    design_id: str,
    exp: str = Query(...),
    sig: str = Query(...),
) -> ThreePenCommittedDesign | JSONResponse:
    settings = get_settings()
    lowered_design_id = design_id.lower()
    lowered_sig = sig.lower()
    valid = (
        len(lowered_design_id) == 64
        and all(c in "0123456789abcdef" for c in lowered_design_id)
        and exp.isascii()
        and exp.isdigit()
        and len(lowered_sig) == 64
        and all(c in "0123456789abcdef" for c in lowered_sig)
    )
    reason = "malformed_token"
    if valid:
        try:
            valid, reason = design_tokens.verify_design_token(
                design_id=lowered_design_id,
                exp=int(exp),
                sig=lowered_sig,
                secret=settings.hmac_secret,
                previous_secret=settings.hmac_previous_secret,
            )
        except (TypeError, ValueError, UnicodeError):
            # Token parsing is attacker-controlled; never let it become a 500.
            valid, reason = False, "malformed_token"
    if not valid:
        # Verifier reasons are server-side diagnostics only; they MUST NOT
        # reach the buyer. Keep the stable code and the 403 status.
        log.info("three_pen.design token rejected: %s", reason)
        return _error(403, "token_invalid", "Invalid design token.")
    sidecar = await three_pen_store.get_sidecar(design_id.lower())
    if sidecar is None:
        return _error(404, "result_not_found", "Unknown three-pen design.")
    try:
        # Construction verifies the committed plot bytes against the pinned hash
        # and the canonical compose body against the commit schema.
        return ThreePenCommittedDesign(**sidecar)
    except Exception:
        return _error(500, ErrorCode.PROCESSING_FAILED, "Stored three-pen design is invalid.")
