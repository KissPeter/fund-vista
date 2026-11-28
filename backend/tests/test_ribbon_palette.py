"""Ribbon palette contract: pinned arrays, resampling and edge order."""

from __future__ import annotations

import re

from backend.ribbon.config import RAINBOW_HEX, STABILIO_HEX
from backend.ribbon.palette import colors_for
from backend.ribbon.render import render_ribbon
from backend.ribbon.schemas import RenderRequest


def test_stabilo_returns_pinned_six_in_order():
    assert colors_for("stabilo", 6, 123) == list(STABILIO_HEX)
    assert len(colors_for("stabilo", 10, 123)) == 6


def test_rainbow_resamples_pinned_seven_to_three_and_ten():
    three = colors_for("rainbow", 3, 123)
    ten = colors_for("rainbow", 10, 123)
    assert len(three) == 3 and len(ten) == 10
    assert three == [RAINBOW_HEX[0], RAINBOW_HEX[3], RAINBOW_HEX[6]]
    assert ten[0] == RAINBOW_HEX[0] and ten[-1] == RAINBOW_HEX[-1]
    assert all(color in RAINBOW_HEX for color in ten)


def test_seed_palette_is_repeatable():
    assert colors_for("seed", 7, 20261128) == colors_for("seed", 7, 20261128)
    assert colors_for("seed", 7, 20261129) != colors_for("seed", 7, 20261128)


def test_first_and_last_colours_land_on_opposite_edges():
    svg, _counts, _warnings = render_ribbon(
        RenderRequest(seed=9, palette="rainbow", strands=4)
    )
    strokes = re.findall(r'<g id="ribbon-(\d+)"[^>]*stroke="(#[0-9a-f]{6})"', svg)
    strokes.sort(key=lambda item: int(item[0]))
    assert strokes[0][1] == colors_for("rainbow", 4, 9)[0]
    assert strokes[-1][1] == colors_for("rainbow", 4, 9)[-1]
    assert strokes[0][1] != strokes[-1][1]
