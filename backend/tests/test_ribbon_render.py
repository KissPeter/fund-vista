"""Ribbon SVG contract: dimensions, draw order, precision and stamp."""

from __future__ import annotations

import re

import pytest

from backend.penplot import router as penplot_router
from backend.penplot.config import Settings
from backend.ribbon.config import STABILIO_HEX, STABILIO_NAMES
from backend.ribbon.render import render_ribbon
from backend.ribbon.schemas import RenderRequest


def test_svg_has_one_polyline_per_strand_copy():
    svg, counts, warnings = render_ribbon(RenderRequest(seed=11, copies_per_strand=3))
    assert svg.count("<polyline") == 6 * 3
    assert counts["strands"] == 6
    assert counts["moves"] > 0 and counts["samples"] > 0
    assert warnings == []


def test_dimensions_caps_joins_and_no_text_or_images():
    svg, _counts, _warnings = render_ribbon(RenderRequest(seed=12))
    assert svg.startswith('<svg xmlns="http://www.w3.org/2000/svg" width="210mm"')
    assert 'height="297mm" viewBox="0 0 700 990"' in svg
    assert 'stroke-linecap="round"' in svg and 'stroke-linejoin="round"' in svg
    assert "<text" not in svg and "<image" not in svg
    assert "<script" not in svg and "<style" not in svg
    assert "xlink:href" not in svg and "<use" not in svg


@pytest.mark.parametrize(
    "pen_tip_mm, expected",
    [(1.0, "3.333"), (3.0, "10.000")],
)
def test_stroke_width_is_converted_from_mm_to_user_units(pen_tip_mm, expected):
    """One user unit is 0.3 mm, so the physical nib width must be scaled."""
    svg, _counts, _warnings = render_ribbon(
        RenderRequest(seed=16, pen_tip_mm=pen_tip_mm)
    )
    widths = set(re.findall(r'stroke-width="([0-9.]+)"', svg))
    assert widths == {expected}


def test_the_crossings_gate_is_passed_into_the_walk(monkeypatch):
    """render_ribbon is the only bridge from the request to the walk vocabulary."""
    from backend.ribbon import render as render_module
    from backend.ribbon.walk import WalkResult

    seen: list[object] = []

    def capturing(spec):
        seen.append(spec)
        return WalkResult(samples=[], moves=(), arc_length=0.0, complete=True)

    monkeypatch.setattr(render_module, "random_walk", capturing)
    render_ribbon(RenderRequest(seed=17))
    render_ribbon(RenderRequest(seed=17, crossings=True))
    assert [spec.crossings for spec in seen] == [False, True]


def test_draw_order_is_descending_and_group_ids_carry_index_and_colour():
    """#1480 (owner 2026-11-30): one group per strand, id
    ``<1-based index>-<colour name>``, drawn K-1 -> 0 so strand 1 is on top."""
    svg, _counts, _warnings = render_ribbon(RenderRequest(seed=13))
    groups = re.findall(r'<g id="(\d+)-([a-z][a-z0-9-]*)"[^>]*stroke="(#[0-9a-f]{6})"', svg)
    assert [int(index) for index, _name, _hex in groups] == [6, 5, 4, 3, 2, 1]
    assert [name for _index, name, _hex in groups] == list(reversed(STABILIO_NAMES))
    assert [hex_value for _index, _name, hex_value in groups] == list(reversed(STABILIO_HEX))


def test_each_strand_group_is_unique_and_carries_both_copies():
    """#1480: one printable line per group; the copies of a strand stay inside
    its group, and the ids are unique."""
    svg, _counts, _warnings = render_ribbon(RenderRequest(seed=20261128, tries=1))
    ids = re.findall(r'<g id="([^"]+)"', svg)
    assert len(ids) == 6 and len(set(ids)) == 6
    bodies = re.findall(r'<g id="[^"]+"[^>]*>(.*?)</g>', svg, re.S)
    assert [body.count("<polyline") for body in bodies] == [2, 2, 2, 2, 2, 2]


def test_group_ids_pass_the_vector_layer_pattern():
    """The convert layer split MUST preserve exactly the ids the render emits
    (#1480): the pinned pattern in ``svg_vector`` is checked against every
    palette's names, so palette and pattern cannot drift apart."""
    from backend.penplot.svg_vector import RIBBON_LAYER_GROUP_RE
    from backend.ribbon.palette import names_for

    for palette, strand_counts in (("stabilo", (6,)), ("rainbow", (3, 6, 10)),
                                   ("seed", (3, 6, 10))):
        for strands in strand_counts:
            for k, name in enumerate(names_for(palette, strands, 20261128)):
                gid = f"{k + 1}-{name}"
                assert RIBBON_LAYER_GROUP_RE.fullmatch(gid), (palette, gid)


def test_numbers_use_fixed_precision_and_plain_coordinates():
    svg, _counts, _warnings = render_ribbon(RenderRequest(seed=14))
    for block in re.findall(r'<polyline points="([^"]+)"', svg):
        for pair in block.split():
            x, y = pair.split(",")
            assert re.fullmatch(r"-?\d+\.\d{3}", x)
            assert re.fullmatch(r"-?\d+\.\d{3}", y)
    assert "transform=" not in svg


def test_stamp_uses_fixed_empty_title_and_is_byte_identical(monkeypatch):
    settings = Settings().model_copy(update={
        "svg_creator": "Pen Pixel Shop",
        "svg_rights": "(c) 2026 Pen Pixel Shop",
        "svg_license": "all-rights-reserved",
    })
    monkeypatch.setattr(penplot_router, "_settings", settings)
    first, _c1, _w1 = render_ribbon(RenderRequest(seed=15))
    second, _c2, _w2 = render_ribbon(RenderRequest(seed=15))
    assert first == second
    assert "<metadata" in first
    assert "<title>" not in first
    assert "20261128" not in first and "seed" not in first


DEFAULT_BODY = {
    "palette": "stabilo",
    "strands": 6,
    "tries": 6,
    "pen_tip_mm": 1.0,
    "copies_per_strand": 2,
    "offset_mm": 0.5,
}
FILL_SEEDS = (20261128, 2702369556, 777)


def _polyline_points(svg: str) -> list[tuple[float, float]]:
    points: list[tuple[float, float]] = []
    for block in re.findall(r'<polyline points="([^"]+)"', svg):
        for pair in block.split():
            x, y = pair.split(",")
            points.append((float(x), float(y)))
    return points


def test_default_bodies_fill_the_a4_artwork_box():
    """Issue 1475: a default draft must cover the sheet, not a stamp-sized island."""
    for seed in FILL_SEEDS:
        svg, counts, warnings = render_ribbon(RenderRequest(seed=seed, **DEFAULT_BODY))
        points = _polyline_points(svg)
        assert points
        assert counts["moves"] > 0
        assert warnings == []
        xs = [point[0] for point in points]
        ys = [point[1] for point in points]
        assert min(xs) >= 0.0 and max(xs) <= 700.0
        assert min(ys) >= 0.0 and max(ys) <= 990.0
        assert max(xs) - min(xs) >= 490.0
        assert max(ys) - min(ys) >= 594.0


def test_default_bodies_render_byte_identically_and_differ_by_seed():
    """The same default request is byte-stable; a different seed changes the path."""
    first, _counts, _warnings = render_ribbon(
        RenderRequest(seed=20261128, **DEFAULT_BODY)
    )
    again, _counts, _warnings = render_ribbon(
        RenderRequest(seed=20261128, **DEFAULT_BODY)
    )
    other, _counts, _warnings = render_ribbon(
        RenderRequest(seed=2702369556, **DEFAULT_BODY)
    )
    assert first == again
    assert first != other
    assert _polyline_points(first) != _polyline_points(other)
