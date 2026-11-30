"""Compose a ribbon draft SVG from a validated request.

The backend is the only composer: markup, dimensions, colours, draw order and
the provenance stamp all live here. Both the draft preview and the imported
penplot image come from this function through the same cached helper.
"""

from __future__ import annotations

from collections.abc import Callable

from backend.penplot import svgmeta
from backend.ribbon.config import CANVAS_UNITS, UNIT_MM
from backend.ribbon.geometry import P, strand_polylines
from backend.ribbon.palette import colors_for, names_for
from backend.ribbon.schemas import RenderRequest
from backend.ribbon.walk import WalkSpec, random_walk


def render_ribbon(
    body: RenderRequest, cancel: Callable[[], bool] | None = None,
) -> tuple[str, dict[str, int], list[str]]:
    """Return ``(svg, path_counts, warnings)`` for one validated request."""
    from backend.penplot.router import get_settings

    colors = colors_for(body.palette, body.strands, body.seed)
    names = names_for(body.palette, body.strands, body.seed)
    result = random_walk(WalkSpec(
        seed=body.seed,
        strands=body.strands,
        tries=body.tries,
        pen_tip_mm=body.pen_tip_mm,
        copies_per_strand=body.copies_per_strand,
        offset_mm=body.offset_mm,
        crossings=body.crossings,
        cancel=cancel,
    ))
    polylines = strand_polylines(
        result.samples, body.strands, P,
        body.copies_per_strand, body.offset_mm,
    )

    width, height = CANVAS_UNITS
    parts = [
        '<svg xmlns="http://www.w3.org/2000/svg" '
        'width="210mm" height="297mm" '
        f'viewBox="0 0 {width} {height}">'
    ]
    # Draw order is K-1 down to 0, so k=0 (the left edge) lands on top.
    # Group id is ``<1-based strand index>-<colour name>`` (pen-pixel-shop
    # #1480 owner decision): one printable group per line, both copies of
    # the strand inside it, and the index recoverable from the id, so the
    # fulfillment mapper resolves id index ``i`` to strand ``k = i - 1`` and
    # keeps the pen cycle the legacy ``ribbon-<k>`` ids produced.
    for k in range(body.strands - 1, -1, -1):
        color = colors[k]
        parts.append(
            f'<g id="{k + 1}-{names[k]}" fill="none" stroke="{color}" '
            f'stroke-width="{body.pen_tip_mm / UNIT_MM:.3f}" '
            'stroke-linecap="round" stroke-linejoin="round">'
        )
        for points in polylines[k]:
            parts.append(f'<polyline points="{points}"/>')
        parts.append("</g>")
    parts.append("</svg>")
    svg = "\n".join(parts) + "\n"

    # Fixed inputs only: no request value, locale or date may enter the stamp.
    svg = svgmeta.stamp(
        svg, get_settings(), title="", description="", require_owner=True
    )

    # Only build warnings live here. Request-level warnings (strand pinning)
    # are owned by the router so a cache hit does not duplicate them.
    warnings: list[str] = []
    if result.budget_reached:
        warnings.append("time_budget_reached")
    if not result.complete:
        warnings.append("walk_incomplete")
    path_counts = {
        "strands": body.strands,
        "moves": len(result.moves),
        "samples": len(result.samples),
    }
    return svg, path_counts, warnings
