"""Render deterministic three-pen SVGs and map logical layers to pens."""

from __future__ import annotations

import hashlib

from backend.fulfillment.ink_split import INK_HEX
from backend.three_pen.config import (
    ALLOWED_PENS,
    LAYER_IDS,
    SHEET_H_MM,
    SHEET_W_MM,
    STROKE_MM,
    THREE_PEN_INK_ORDER,
)
from backend.three_pen.geometry import GeometryResult, f, generate, geometry_source_version as _geometry_source_version
from backend.three_pen.schemas import ThreePenDesignRequest


def geometry_source_version() -> str:
    """Short hash of geometry and render contracts."""
    sources: list[bytes] = []
    for path in (__file__, __file__.replace("render.py", "geometry.py")):
        try:
            with open(path, "rb") as fh:
                sources.append(fh.read())
        except OSError:
            sources.append(path.encode("utf-8"))
    sources.append(",".join(LAYER_IDS).encode("utf-8"))
    sources.append(",".join(THREE_PEN_INK_ORDER).encode("utf-8"))
    return hashlib.sha256(b"\n".join(sources)).hexdigest()[:12]


def map_layer_inks(
    primary_pen: str,
    secondary_pen: str | None = None,
    third_pen: str | None = None,
) -> dict[str, str]:
    """Map the three logical layers to pens on white paper.

    When the secondary and third pens are omitted they are derived cyclically
    from ``THREE_PEN_INK_ORDER`` after the primary pen, so the three layers
    stay distinct. Explicit choices override the derived pens.
    """
    if primary_pen not in ALLOWED_PENS:
        raise ValueError("unsupported pen")
    order = list(THREE_PEN_INK_ORDER)
    start = order.index(primary_pen)
    rotated = order[start:] + order[:start]
    mapped = [primary_pen, rotated[1], rotated[2]]
    if secondary_pen is not None:
        if secondary_pen not in ALLOWED_PENS:
            raise ValueError("unsupported pen")
        mapped[1] = secondary_pen
    if third_pen is not None:
        if third_pen not in ALLOWED_PENS:
            raise ValueError("unsupported pen")
        mapped[2] = third_pen
    if len(set(mapped)) != 3:
        raise ValueError("layer ink mapping must be distinct")
    return dict(zip(LAYER_IDS, mapped, strict=True))


def _svg(groups: list[tuple[str, str, str]]) -> str:
    head = (
        '<svg xmlns="http://www.w3.org/2000/svg" '
        'xmlns:inkscape="http://www.inkscape.org/namespaces/inkscape" '
        f'width="{f(SHEET_W_MM)}mm" height="{f(SHEET_H_MM)}mm" '
        f'viewBox="0 0 {f(SHEET_W_MM)} {f(SHEET_H_MM)}">'
    )
    body: list[str] = []
    for layer_id, ink_hex, d in groups:
        if not d:
            continue
        label = map_label(layer_id, {layer_id: _ink_name_from_hex(ink_hex)})
        body.append(
            f'<g id="{layer_id}" inkscape:label="{label}" inkscape:groupmode="layer" '
            f'fill="none" stroke="{ink_hex}" stroke-width="{f(STROKE_MM)}" '
            f'stroke-linecap="round" stroke-linejoin="round"><path d="{d}"/></g>'
        )
    return head + "\n" + "\n".join(body) + "\n</svg>\n"


def _ink_name_from_hex(ink_hex: str) -> str:
    for name, hex_value in INK_HEX.items():
        if hex_value.lower() == ink_hex.lower():
            return name
    return ink_hex


def map_label(layer_id: str, layer_inks: dict[str, str]) -> str:
    ink = layer_inks[layer_id]
    return f"{layer_id} ({ink})"


def render_svgs(body: ThreePenDesignRequest) -> tuple[GeometryResult, dict[str, str], str, str]:
    """Return geometry, layer ink map, preview SVG and plot SVG."""
    geometry = generate(body)
    layer_inks = map_layer_inks(body.pen, body.secondary_pen, body.third_pen)
    preview_groups: list[tuple[str, str, str]] = []
    plot_groups: list[tuple[str, str, str]] = []
    for layer_id in LAYER_IDS:
        layer = geometry.layers[layer_id]
        d = "".join(layer.d)
        ink_name = layer_inks[layer_id]
        ink_hex = INK_HEX[ink_name]
        preview_groups.append((layer_id, ink_hex, d))
        plot_groups.append((layer_id, "#000000", d))
    preview_svg = _render_with_labels(preview_groups, layer_inks)
    plot_svg = _render_with_labels(plot_groups, layer_inks)
    return geometry, layer_inks, preview_svg, plot_svg


def _render_with_labels(groups: list[tuple[str, str, str]], layer_inks: dict[str, str]) -> str:
    head = (
        '<svg xmlns="http://www.w3.org/2000/svg" '
        'xmlns:inkscape="http://www.inkscape.org/namespaces/inkscape" '
        f'width="{f(SHEET_W_MM)}mm" height="{f(SHEET_H_MM)}mm" '
        f'viewBox="0 0 {f(SHEET_W_MM)} {f(SHEET_H_MM)}">'
    )
    body: list[str] = []
    for layer_id, ink_hex, d in groups:
        if not d:
            continue
        label = map_label(layer_id, layer_inks)
        body.append(
            f'<g id="{layer_id}" inkscape:label="{label}" inkscape:groupmode="layer" '
            f'fill="none" stroke="{ink_hex}" stroke-width="{f(STROKE_MM)}" '
            f'stroke-linecap="round" stroke-linejoin="round"><path d="{d}"/></g>'
        )
    return head + "\n" + "\n".join(body) + "\n</svg>\n"
