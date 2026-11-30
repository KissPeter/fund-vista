"""Preview and plot rendering contract for the three-pen pattern."""

from __future__ import annotations

import re
import sys

import pytest

from backend.three_pen.config import THREE_PEN_INK_ORDER
from backend.three_pen.render import geometry_source_version, map_layer_inks, render_svgs
from backend.three_pen.schemas import ThreePenDesignRequest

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

LAYER_IDS = ("three-pen-blue", "three-pen-pink", "three-pen-orange")
# Project INK_HEX (fulfillment/ink_split.py), not the reference Python colours.
INK_HEX = {
    "blue": "#2456a6",
    "red": "#c0392b",
    "green": "#1e7a46",
    "black": "#1a1a1a",
}
INK_ROTATION = {
    "blue": ("blue", "red", "green"),
    "red": ("red", "green", "black"),
    "green": ("green", "black", "blue"),
    "black": ("black", "blue", "red"),
}


def _body(**overrides):
    return ThreePenDesignRequest(**{**BOOT_BODY, **overrides})


def _groups(svg: str):
    return re.findall(r"<g id=.*?</g>", svg, re.DOTALL)


def _strokes(svg: str):
    return [re.search(r'stroke="([^"]+)"', group).group(1) for group in _groups(svg)]


def _labels(svg: str):
    return [
        re.search(r'inkscape:label="([^"]+)"', group).group(1)
        for group in _groups(svg)
    ]


def _paths(svg: str):
    return re.findall(r'<path d="([^"]+)"/>', svg)


def test_preview_uses_mapped_ink_and_plot_uses_black():
    _, layer_inks, preview, plot = render_svgs(_body())
    assert tuple(layer_inks.values()) == INK_ROTATION["blue"]
    assert _strokes(preview) == [INK_HEX[ink] for ink in layer_inks.values()]
    assert _strokes(plot) == ["#000000"] * 3
    expected_labels = [
        f"{layer} ({ink})" for layer, ink in zip(LAYER_IDS, layer_inks.values(), strict=True)
    ]
    assert _labels(preview) == expected_labels
    assert _labels(plot) == expected_labels


@pytest.mark.parametrize(("primary", "expected"), INK_ROTATION.items())
def test_all_four_pen_rotations_are_backend_owned(primary, expected):
    assert THREE_PEN_INK_ORDER == ("blue", "red", "green", "black")
    mapped = map_layer_inks(primary)
    assert tuple(mapped[layer] for layer in LAYER_IDS) == expected
    assert len(set(mapped.values())) == 3
    _, layer_inks, _, _ = render_svgs(_body(pen=primary))
    assert layer_inks == mapped
    assert not any(name.startswith("src.") or name.startswith("threePen") for name in sys.modules)


def test_preview_and_plot_share_identical_path_data():
    _, _, preview, plot = render_svgs(_body())
    assert _paths(preview) == _paths(plot)
    assert _strokes(preview) != _strokes(plot)


def test_registration_crosses_are_drawn_on_every_layer():
    _, _, preview, _ = render_svgs(_body())
    expected = (
        "M7.00 10.00L13.00 10.00",
        "M10.00 7.00L10.00 13.00",
        "M197.00 287.00L203.00 287.00",
        "M200.00 284.00L200.00 290.00",
    )
    assert len(_groups(preview)) == 3
    for data in _paths(preview):
        assert data.endswith("".join(expected))
        assert data.count("M7.00 10.00L13.00 10.00") == 1


def test_no_text_image_script_style_or_external_reference():
    _, _, preview, plot = render_svgs(_body())
    for svg in (preview, plot):
        lowered = svg.lower()
        for forbidden in (
            "<text", "<image", "<script", "<style", "xlink:href", "clippath", "<mask"
        ):
            assert forbidden not in lowered


def test_geometry_version_is_twelve_hex_and_stable():
    first = geometry_source_version()
    assert re.fullmatch(r"[0-9a-f]{12}", first)
    assert geometry_source_version() == first
