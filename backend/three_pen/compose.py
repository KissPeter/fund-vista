"""Single composer path for three-pen sheets."""

from __future__ import annotations

import hashlib
import json
from typing import Literal

from backend.fulfillment.ink_split import INK_HEX
from backend.penplot.compose_sheet import compose_sheet_svg
from backend.penplot.schemas import ComposeSheetRequest
from backend.three_pen.schemas import ThreePenDesignRequest

#: Order ink is fixed black; the preview uses the mapped primary pen's INK_HEX.
ORDER_INK_HEX = "#000000"

# Canonical compose furniture. The backend owns these values; the shop MUST
# consume `compose_body` from the sidecar instead of rebuilding this spec. The
# frame, title block and label markers MUST be present in both the preview and
# the inline order answer. A4 portrait and the pinned geometry MUST stay fixed.
COMPOSE_LAYOUT = {
    "page": {
        "orientation": "portrait",
        "margin_mm": 10.0,
        "padding_mm": 5.0,
        "frame": True,
        "frame_radius_mm": 2.0,
    },
    "label": {
        "align": "right",
        "height_mm": 5.0,
        "font": "znikoslsvginot",
        "border": True,
        "border_radius_mm": 2.0,
        "pad_left_mm": 0.0,
        "pad_right_mm": 0.0,
        "placement": "inside",
    },
}
COMPOSE_LINES = []
COMPOSE_CONTEXT_TABLE = {
    "enabled": False,
    "position": "top-right",
    "rows": [{"label": "Pens", "value": "blue,red,green"}],
    "pads": {"left": 10.0, "right": 10.0, "top": 10.0, "bottom": 10.0},
}


def _context_table(pens: list[str] | None = None) -> dict[str, object]:
    chosen = [p for p in pens or [] if p]
    value = ",".join(chosen) if chosen else "blue,red,green"
    return {
        "enabled": False,
        "position": "top-right",
        "rows": [{"label": "Pens", "value": value}],
        "pads": {"left": 10.0, "right": 10.0, "top": 10.0, "bottom": 10.0},
    }


def canonical_compose_body(
    svg: str, *, artwork: Literal["image", "inline"], ink_hex: str, pens: list[str] | None = None
) -> ComposeSheetRequest:
    """The one canonical compose request; only svg, artwork and ink vary."""
    return ComposeSheetRequest(
        svg=svg,
        ink_hex=ink_hex,
        layout=COMPOSE_LAYOUT,
        lines=COMPOSE_LINES,
        context_table=_context_table(pens),
        artwork=artwork,
        preview="svg",
        store=False,
    )


def canonical_compose_payload(svg: str, *, pens: list[str] | None = None) -> dict[str, object]:
    """Canonical wire body minus artwork and ink, ready for the sidecar.

    `svg` is the committed artwork for that path: the preview body carries the
    preview SVG, while the sidecar carries the committed plot SVG so the shop
    can compose the order with no local layout spec.
    """
    body = canonical_compose_body(svg, artwork="image", ink_hex=ORDER_INK_HEX, pens=pens)
    payload = body.model_dump(mode="json")
    payload.pop("artwork")
    payload.pop("ink_hex")
    return payload


def layout_key(design: ThreePenDesignRequest | None = None) -> str:
    """Hash of the canonical layout, lines and table (no artwork or ink)."""
    payload = canonical_compose_payload("<svg/>")
    payload.pop("svg")
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def compose_preview_sheet(preview_svg: str, *, pen: str, pens: list[str] | None = None, max_svg_bytes: int) -> str:
    """Compose the buyer-visible sheet with the mapped primary pen ink."""
    body = canonical_compose_body(preview_svg, artwork="image", ink_hex=INK_HEX[pen], pens=pens)
    return compose_sheet_svg(body, max_svg_bytes=max_svg_bytes)


def compose_order_sheet(plot_svg: str, *, max_svg_bytes: int) -> str:
    """Compose the order sheet from committed plot bytes with black ink."""
    body = canonical_compose_body(plot_svg, artwork="inline", ink_hex=ORDER_INK_HEX)
    return compose_sheet_svg(body, max_svg_bytes=max_svg_bytes)
