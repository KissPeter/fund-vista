"""Fulfillment endpoints (fund-vista #147, shop #1079).

``POST /v1/fulfill/ink-split`` - one SVG per distinct ink from the purchased
design's layer-grouped draft. The request carries the design's HMAC token,
the render params persisted on the WordPress order (the shop half of #1079)
and the order's ink assignments.

The purchased design is read from the penplot image store first: the bytes
the buyer's import persisted (the order's ``POST /v1/images/{id}/retain``
keeps them for the retained TTL; the weather import retains at import).
For the airport, traffic and ribbon kinds the draft is re-rendered through
the cache-aware render path only as a fallback, when no intact stored copy
exists (missing, expired, not an SVG, not UTF-8, or hash drift). The
weather kind NEVER re-renders: its ERA5T values are revised after purchase,
so a re-render would hash differently. A missing or non-intact weather copy
answers ``410 weather_design_unavailable``. A re-render never runs when the
stored design is intact, so a renderer or data-source change after purchase
cannot break a paid order.

Guard rails:

- the token triple is verified with the shared shop secret (same HMAC as
  ``/v1/tokens``) - an unauthenticated fulfillment call never reads or renders;
- the draft used for the split - stored or re-rendered - must hash back to
  the ``design_id`` (sha256 of the exact bytes); the stored file name is
  never trusted. With no intact stored copy and a re-render that does not
  match, the call fails loudly with ``409 design_mismatch`` instead of
  plotting the wrong art;
- every pass file is validated by the same vector parser the import
  endpoints use, so an unplottable file can't leave the service.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import os
import re
import time

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from backend.airports import router as airports_router
from backend.airports.schemas import ATTRIBUTION as AIRPORT_ATTRIBUTION
from backend.airports.schemas import RenderRequest as AirportRenderRequest
from backend.fulfillment import ink_split as splitter
from backend.fulfillment.schemas import (
    InkFileOut,
    InkSplitRequest,
    InkSplitResponse,
)
from backend.pcb import cache as pcb_cache
from backend.pcb.schemas import PcbRenderParams
from backend.pcb.sheet import sheet_from_source
from backend.http import error_response
from backend.penplot import imaging
from backend.penplot.errors import PenPlotError, svg_locked
from backend.penplot import tokens as design_tokens
from backend.penplot.config import Settings
from backend.penplot.pipeline import run_convert
from backend.penplot.router import require_rate_limit
from backend.penplot.router import store as penplot_store
from backend.penplot.schemas import ConvertParams
from backend.penplot.svgmeta import stamp as svgmeta_stamp
from backend.ribbon import router as ribbon_router
from backend.ribbon.schemas import RenderRequest as RibbonRenderRequest
from backend.traffic import router as traffic_router
from backend.traffic.schemas import ATTRIBUTION as TRAFFIC_ATTRIBUTION
from backend.traffic.schemas import RenderRequest as TrafficRenderRequest
from backend.weather.config import ATTRIBUTION as WEATHER_ATTRIBUTION

log = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/fulfill", tags=["fulfillment-v1"])

_settings = Settings()


def _verify(body: InkSplitRequest) -> JSONResponse | None:
    """Enforce the design token: 410 expired, 403 otherwise-invalid."""
    valid, reason = design_tokens.verify_design_token(
        design_id=body.design.design_id.lower(),
        exp=body.design.exp,
        sig=body.design.sig,
        secret=_settings.hmac_secret,
        previous_secret=_settings.hmac_previous_secret,
    )
    if valid:
        return None
    log.warning("fulfill.ink-split design=%s refused: %s",
                body.design.design_id[:12], reason)
    if reason == "expired":
        return error_response(410, "token_expired",
                              "Design token expired; re-rendering needs a valid token.")
    return error_response(403, "token_invalid", f"Design token refused ({reason}).")


def _parse_params(kind: str, params: dict[str, object]) -> object | JSONResponse:
    """Validate the persisted render body against the kind's RenderRequest.

    The record carries its own ``kind`` marker key (the shop stores
    ``{kind, ...renderBody}``); it is not part of the render schema and must
    agree with the top-level ``kind``.
    """
    cleaned = {k: v for k, v in params.items() if k != "kind"}
    model = {
        "traffic": TrafficRenderRequest,
        "pcb": PcbRenderParams,
        "ribbon": RibbonRenderRequest,
    }.get(kind, AirportRenderRequest)
    try:
        return model(**cleaned)  # type: ignore[call-arg]
    except ValidationError as exc:
        first = exc.errors()[0] if exc.errors() else {}
        loc = ".".join(str(p) for p in first.get("loc", ()))
        return error_response(
            422, "invalid_params",
            f"Render params do not match the {kind} render schema"
            + (f" ({loc}: {first.get('msg')})" if loc else f": {exc.error_count()} error(s)."),
        )


def _stored_design_svg(design_id: str) -> str | None:
    """The purchased design's own stored SVG, when it is intact.

    Returns the text only when the image store holds ``design_id`` as an
    ``.svg`` file, the bytes decode as UTF-8 and their digest equals
    ``design_id``. Anything else (missing, expired, non-SVG, not UTF-8, hash
    drift) returns None and the caller falls back to the re-render.
    """
    path = penplot_store.find_image(design_id)
    if path is None or os.path.splitext(path)[1].lower() != ".svg":
        return None
    try:
        with open(path, "rb") as fh:
            text = fh.read().decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        log.warning("fulfill.ink-split design=%s stored copy unreadable: %s",
                    design_id[:12], exc)
        return None
    if splitter.design_id_for(text) != design_id:
        log.warning("fulfill.ink-split design=%s stored copy fails the hash check",
                    design_id[:12])
        return None
    return text


_PLACE_RE = re.compile(r"^[A-Za-z0-9]{1,8}$")


def _place_from_params(params: dict[str, object]) -> str:
    """The file-title place for a stored design, without schema validation.

    The raw ``icao`` of the persisted params when it is a short alphanumeric
    string, else a generic label. Titles only; never used to render.
    """
    icao = params.get("icao")
    if isinstance(icao, str) and _PLACE_RE.match(icao.strip()):
        return icao.strip().upper()
    return "design"


@router.post("/ink-split", response_model=InkSplitResponse,
              dependencies=[Depends(require_rate_limit)])
async def ink_split(body: InkSplitRequest, request: Request) -> InkSplitResponse | JSONResponse:
    """Split the purchased design into the files the shop delivers.

    Airport, traffic and ribbon return one layered SVG with the buyer's real
    pen colours on named groups; other kinds keep the one-file-per-ink
    contract.

    ``kind`` picks the artwork's renderer (airport or traffic); ``params`` is
    the exact render body persisted on the order. The purchased design is
    read from the image store first and hash-checked against ``design_id``.
    Only when no intact stored copy exists is the draft re-rendered (the
    cache-first render path), and that draft is hash-checked too. The
    draft is then rendered with the documented group-id → ink mapping;
    empty layers produce nothing.
    """
    started = time.monotonic()
    # Phase 6: plotter SVG leaves the backend only for the shop server's
    # internal channel (which then hands it to the WordPress bridge).
    if not _settings.allow_svg:
        raise svg_locked()
    refused = _verify(body)
    if refused is not None:
        return refused
    if isinstance(body.params.get("kind"), str) and body.params["kind"] != body.kind:
        return error_response(422, "invalid_params",
                              "params.kind disagrees with the request kind.")

    endpoint = "/v1/fulfill/ink-split"
    design_id = body.design.design_id.lower()
    if body.kind == "pcb":
        # A PCB sheet is not in the image store: the draft is the sheet the
        # render cached, or, when that is gone, the stored source re-plotted.
        drafted = await _pcb_draft(body)
        if isinstance(drafted, JSONResponse):
            return drafted
        svg_text, warnings, cache_hit, place, group_ink, attribution, pen_ink = drafted
    else:
        if body.kind == "traffic":
            attribution = TRAFFIC_ATTRIBUTION
            group_ink = _traffic_mapper(body.inks)
        elif body.kind == "weather":
            attribution = WEATHER_ATTRIBUTION
            group_ink = _weather_mapper(body.inks)
        elif body.kind == "ribbon":
            attribution = "Ribbon pattern generated by fund-vista."
            group_ink = _ribbon_mapper(body.inks)
        else:
            attribution = AIRPORT_ATTRIBUTION
            group_ink = _airport_mapper(body.inks)

        pen_ink = body.inks.pen

        # The stored design goes first and needs no schema check: an intact paid
        # design must not 422 because the persisted params drifted from the schema.
        stored = _stored_design_svg(design_id)
        if stored is not None:
            # The purchased bytes themselves: no renderer, no upstream calls.
            svg_text = stored
            place = _place_from_params(body.params)
            warnings, cache_hit = ["fulfilled_from_stored_design"], True
        else:
            if body.kind == "weather":
                return error_response(
                    410, "weather_design_unavailable",
                    "The retained weather design is gone and weather is never re-rendered "
                    "(ERA5T values change after purchase). Re-import the design to order again.",
                )
            parsed = _parse_params(body.kind, body.params)
            if isinstance(parsed, JSONResponse):
                return parsed
            if body.kind == "traffic":
                info = await traffic_router.render_document(parsed, request, endpoint, started)
                if isinstance(info, JSONResponse):
                    return info
                svg_text, warnings, cache_hit = info["svg_text"], info["warnings"], info["cache_hit"]
                place = info["icao"]
            elif body.kind == "ribbon":
                # Same cached helper as /v1/ribbon/render: the re-render cannot
                # drift from the draft the buyer imported.
                info = await ribbon_router.render_document(parsed, request, endpoint, started)
                svg_text, warnings, cache_hit = info["svg_text"], info["warnings"], info["cache_hit"]
                place = "RIBBON"
            else:
                info = await airports_router.render_document(
                    parsed, request, endpoint=endpoint, started_mono=started)
                if isinstance(info, JSONResponse):
                    return info
                # design_id is the hash of the imported (content-cropped) image.
                svg_text = airports_router.crop_svg_to_content(info["svg_text"])
                warnings, cache_hit = info["warnings"], info["cache_hit"]
                place = info["icao"]


    # Whichever draft was used must be the purchased design: sha256 == design_id.
    digest = splitter.design_id_for(svg_text)
    if digest != design_id:
        log.warning("fulfill.ink-split design=%s mismatch: draft=%s",
                    design_id[:12], digest[:12])
        return error_response(
            409, "design_mismatch",
            "No intact stored copy of the purchased design exists and the re-rendered "
            "draft does not match it - the renderer or its data changed since purchase.",
        )

    files: list[InkFileOut] = []
    layered = body.kind in ("airport", "traffic", "ribbon")
    if layered:
        # WordPress receives this one coloured, named-layer SVG; no per-ink
        # passes are produced for these custom designs.
        composite = splitter.composite_by_ink(svg_text, group_ink)
        outputs = [composite] if composite is not None else []
        furniture_ink = ""
    else:
        outputs = splitter.split_by_ink(svg_text, group_ink)
        # The page furniture (frame, title band, tables) is drawn once: on the
        # Pen pass, or on the first pass when the Pen has no layer of its own.
        furniture_ink = (
            pen_ink if any(p.ink == pen_ink for p in outputs)
            else (outputs[0].ink if outputs else "")
        )
    for pass_file in outputs:
        pass_svg = pass_file.svg
        if body.convert is not None:
            try:
                if layered:
                    convert_params = _composite_convert(body.convert, body.kind)
                    composed = await asyncio.to_thread(
                        _compose_pass, pass_file, convert_params,
                        draw_furniture=True, warnings=warnings,
                    )
                    colors, labels = _composite_style(
                        pass_file, group_ink, body.kind, pen_ink, convert_params,
                    )
                    pass_svg = splitter.colorize_composite(composed, colors, labels)
                else:
                    pass_svg = await asyncio.to_thread(
                        _compose_pass, pass_file, body.convert,
                        draw_furniture=pass_file.ink == furniture_ink, warnings=warnings,
                    )
            except PenPlotError as exc:
                log.warning("fulfill.ink-split design=%s pass=%s compose failed: %s",
                            body.design.design_id[:12], pass_file.ink, exc.code)
                return error_response(exc.status, exc.code, exc.message)
        stamped = svgmeta_stamp(pass_svg, _settings, title=f"{place} - {pass_file.ink} pass")
        try:
            imaging.parse_svg_vectors(stamped.encode("utf-8"))
        except Exception as exc:  # unplottable pass: refuse the whole split
            log.warning("fulfill.ink-split design=%s pass=%s unplottable: %s",
                        body.design.design_id[:12], pass_file.ink, exc)
            return error_response(
                422, "unplottable_pass",
                f"The {pass_file.ink} pass is not plottable: {exc}",
            )
        files.append(InkFileOut(
            ink=pass_file.ink, hex=pass_file.hex,
            layers=pass_file.layers, svg=stamped,
        ))

    log.info(
        "fulfill.ink-split kind=%s design=%s place=%s files=%d cache_hit=%s %.2fs",
        body.kind, body.design.design_id[:12], place, len(files), cache_hit,
        time.monotonic() - started,
    )
    return InkSplitResponse(
        design_id=body.design.design_id.lower(),
        kind=body.kind, cache_hit=cache_hit,
        files=files, attribution=attribution, warnings=warnings,
    )


async def _pcb_draft(body: InkSplitRequest):
    """The stored sheet of a PCB design, with the inks its render params gave.

    The sheet SVG and the canonical params it was made with come from the render
    cache by design id; the params must match the stored ones, so the split
    cannot ink a different design. When the sheet is missing but the uploaded
    source is cached, the sheet is re-plotted from it with the request params
    and must hash to the design id. Returns the draft tuple or a refusal.
    """
    parsed = _parse_params(body.kind, body.params)
    if isinstance(parsed, JSONResponse):
        return parsed
    design_id = body.design.design_id.lower()
    found = await pcb_cache.cache_get_many([
        pcb_cache.svg_cache_key(design_id), pcb_cache.params_cache_key(design_id),
        pcb_cache.source_cache_key(design_id),
    ])
    svg_text = found.get(pcb_cache.svg_cache_key(design_id))
    stored = found.get(pcb_cache.params_cache_key(design_id))
    if stored is not None and stored != parsed.model_dump_json():
        return error_response(
            409, "design_mismatch",
            "The render params do not match the purchased design.",
        )
    warnings, cache_hit = [], True
    if svg_text is None:
        # The sheet is gone: re-plot the stored source with the request's params
        # (the same composition as /render) and accept it only if it hashes to
        # the purchased design id.
        source = found.get(pcb_cache.source_cache_key(design_id))
        if source is None:
            return error_response(
                409, "draft_expired",
                "The PCB sheet is no longer cached - re-run POST /v1/pcb/render, then order again.",
            )
        result = await sheet_from_source(base64.b64decode(source), parsed)
        if splitter.design_id_for(result.svg) != design_id:
            return error_response(
                409, "design_mismatch",
                "The stored Gerber does not re-render to the purchased design.",
            )
        svg_text, warnings, cache_hit = result.svg, ["rendered_from_stored_source"], False
    elif stored is None:
        return error_response(
            409, "draft_expired",
            "The PCB sheet is no longer cached - re-run POST /v1/pcb/render, then order again.",
        )
    return (
        svg_text, warnings, cache_hit, "PCB", _pcb_mapper(parsed),
        "PCB layout from the buyer's own Gerber or Excellon file.", parsed.pen,
    )


def _compose_pass(
    pass_file: splitter.InkFile,
    convert: ConvertParams,
    *,
    draw_furniture: bool,
    warnings: list[str],
) -> str:
    """Lay one ink pass out on the buyer's sheet (page, margins, title strip).

    The pass keeps the draft's root tag, so its source size - and with it the
    placement - is identical for every pass and for the preview convert. Only
    the Pen pass draws the furniture; the others reserve the same title strip
    so the artwork registers across pens. Every stroke is black on a plain page
    (the ink is carried by the file name, shop D0): the display colour and
    background of the preview never reach the file.
    """
    params = convert.model_copy(deep=True)
    params.background = "none"
    params.line_color = "black"
    data = pass_file.svg.encode("utf-8")
    result = run_convert(
        image_id=hashlib.sha256(data).hexdigest(),
        image_bytes=data, is_vector=True, src_w=0.0, src_h=0.0,
        params=params, settings=_settings, draw_furniture=draw_furniture,
    )
    for warning in result.warnings:
        if warning not in warnings:
            warnings.append(warning)
    return result.svg_text



def _composite_convert(convert: ConvertParams, kind: str) -> ConvertParams:
    """Force the split that gives each pen its own group on the one sheet.

    The pen colours travel in the renderer groups, so the sheet has to be
    composed on the group-preserving vector path: a raster method (hatch,
    flow, centerline) traces the artwork as pixels and flattens the groups,
    and the one file would arrive as a single black pen. The airport and
    traffic designer tabs are line art (the contour preset), so this only
    ever drops a method that could not carry the groups anyway.
    """
    params = convert.model_copy(deep=True)
    params.methods = ["contour"]
    if kind == "airport":
        params.runway_ink_group = True
        params.layer_groups = False
    elif kind == "traffic":
        params.layer_groups = True
        params.runway_ink_group = False
    elif kind == "ribbon":
        # Each strand group must survive the vector path so the pen mapper can
        # colour it by group id. A raster method would flatten the groups.
        params.layer_groups = True
        params.runway_ink_group = False
    return params


def _composite_style(
    composite: splitter.InkFile,
    group_ink,
    kind: str,
    pen_ink: str,
    convert: ConvertParams,
) -> tuple[dict[str, str], dict[str, str]]:
    """Pick converted group ids → pen colours and Inkscape layer labels.

    The unnamed first group carries the Pen artwork and page furniture; the
    airport's runway strokes land in ``runway-ink``, traffic's movement
    layers keep their draft ids when ``layer_groups`` is on.
    """
    colors: dict[str, str] = {"": splitter.INK_HEX.get(pen_ink, "")}
    labels: dict[str, str] = {"": f"{pen_ink} pen"}
    if kind == "airport":
        for gid in composite.layers:
            if gid in splitter.AIRPORT_RUNWAY_GROUPS:
                ink = group_ink(gid)
                colors["runway-ink"] = splitter.INK_HEX.get(ink, "")
                labels["runway-ink"] = f"{ink} runway-ink"
                break
    elif kind == "traffic" and convert.layer_groups:
        for gid in composite.layers:
            if gid.startswith("traffic-"):
                ink = group_ink(gid)
                colors[gid] = splitter.INK_HEX.get(ink, "")
                labels[gid] = f"{ink} {gid}"
    elif kind == "ribbon" and convert.layer_groups:
        for gid in composite.layers:
            if gid.startswith(splitter.RIBBON_GROUP_PREFIX):
                ink = group_ink(gid)
                colors[gid] = splitter.INK_HEX.get(ink, "")
                labels[gid] = f"{ink} pen ({gid})"
    return colors, labels


def _weather_mapper(inks):
    """Group-id → ink mapping for the weather kind (data layers → their buyer
    ink, basemap and city labels → the Pen)."""
    def group_ink(group_id: str) -> str:
        return splitter.weather_group_ink(group_id, inks.pen, inks.weather_layer_colors)
    return group_ink


def _airport_mapper(inks):
    """Group-id → ink mapping for the airport kind (runway groups → the
    runway ink, everything else → the Pen)."""
    def group_ink(group_id: str) -> str:
        return splitter.airport_group_ink(group_id, inks.pen, inks.runway)
    return group_ink


def _ribbon_mapper(inks):
    """Group-id -> ink mapping for the ribbon kind (four-pen cycle on white)."""
    def group_ink(group_id: str) -> str:
        return splitter.ribbon_group_ink(group_id, inks.pen)
    return group_ink


def _pcb_mapper(params: PcbRenderParams):
    """Group-id → ink mapping for the pcb kind (each enabled sub-layer → its
    resolved ink, anything else → the Pen)."""
    layer_inks = params.enabled_layers()

    def group_ink(group_id: str) -> str:
        return splitter.pcb_group_ink(group_id, params.pen, layer_inks)
    return group_ink


def _traffic_mapper(inks):
    """Group-id → ink mapping for the traffic kind (movement layers → their
    buyer ink, basemap/airfield/category/unknown → the Pen)."""
    def group_ink(group_id: str) -> str:
        return splitter.traffic_group_ink(group_id, inks.pen, inks.layer_colors)
    return group_ink
