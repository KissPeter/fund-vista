"""Ribbon palette contract: pinned arrays, resampling and the mirrored seed ramp."""

from __future__ import annotations

import colorsys
import re

import pytest

from backend.ribbon.config import RAINBOW_HEX, RAINBOW_NAMES, STABILIO_HEX, STABILIO_NAMES
from backend.ribbon.palette import (
    colors_for,
    mirrored_offsets,
    names_for,
    seed_centre,
    seed_ramp,
)
from backend.ribbon.render import render_ribbon
from backend.ribbon.schemas import RenderRequest

HEX = re.compile(r"^#[0-9a-f]{6}$")


def _hsv(color: str) -> tuple[float, float, float]:
    return colorsys.rgb_to_hsv(*tuple(int(color[i:i + 2], 16) / 255 for i in (1, 3, 5)))


def _circular(first: float, second: float) -> float:
    """Signed hue distance ``second - first`` on the unit circle."""
    return ((second - first + 0.5) % 1.0) - 0.5


def test_stabilo_returns_pinned_six_in_order():
    assert colors_for("stabilo", 6, 123) == list(STABILIO_HEX)
    assert len(colors_for("stabilo", 10, 123)) == 6


def test_stabilio_back_strand_is_violet_not_black():
    """#1480 D3 owner decision (2026-11-30): the last colour is violet. The
    shipped stabilo palette MUST NOT carry the black strand again."""
    assert STABILIO_HEX[-1] == "#9b59b6"
    assert "#1a1a1a" not in STABILIO_HEX
    assert colors_for("stabilo", 6, 20261128)[-1] == "#9b59b6"


def test_names_are_index_aligned_with_the_pinned_hexes():
    """#1480 owner decision: every strand group carries its colour NAME; the
    name tables MUST keep the index alignment of the hex tables."""
    assert names_for("stabilo", 6, 123) == list(STABILIO_NAMES)
    assert len(STABILIO_NAMES) == len(STABILIO_HEX)
    assert STABILIO_NAMES == ("yellow", "red", "blue", "green", "brown", "violet")
    assert names_for("rainbow", 7, 123) == list(RAINBOW_NAMES)
    assert len(RAINBOW_NAMES) == len(RAINBOW_HEX)
    three = names_for("rainbow", 3, 123)
    assert three == [RAINBOW_NAMES[0], RAINBOW_NAMES[3], RAINBOW_NAMES[6]]
    # Resampled counts: name i always describes hex i (same source index).
    hex_to_name = dict(zip(RAINBOW_HEX, RAINBOW_NAMES))
    assert [hex_to_name[h] for h in colors_for("rainbow", 10, 7)] == names_for("rainbow", 10, 7)
    # The seed ramp is seed-derived, so it uses the stable index name instead.
    assert names_for("seed", 6, 20261128) == [f"hue-{k}" for k in range(6)]
    with pytest.raises(ValueError):
        names_for("unknown", 6, 1)


def test_stabilo_and_rainbow_are_pinned_not_seed_driven():
    """Only the ``seed`` ramp reads the seed; the pinned arrays ignore it."""
    for seed in (0, 1, 20261128):
        assert colors_for("stabilo", 6, seed) == list(STABILIO_HEX)
        assert colors_for("rainbow", 7, seed) == list(RAINBOW_HEX)


def test_rainbow_resamples_pinned_seven_to_three_and_ten():
    three = colors_for("rainbow", 3, 123)
    ten = colors_for("rainbow", 10, 123)
    assert len(three) == 3 and len(ten) == 10
    assert three == [RAINBOW_HEX[0], RAINBOW_HEX[3], RAINBOW_HEX[6]]
    assert ten[0] == RAINBOW_HEX[0] and ten[-1] == RAINBOW_HEX[-1]
    assert all(color in RAINBOW_HEX for color in ten)


def test_mirrored_offsets_are_symmetric_about_the_middle():
    assert mirrored_offsets(6) == [-2.5, -1.5, -0.5, 0.5, 1.5, 2.5]
    assert mirrored_offsets(7) == [-3.0, -2.0, -1.0, 0.0, 1.0, 2.0, 3.0]
    assert mirrored_offsets(1) == [0.0]
    for strands in (3, 6, 7, 10):
        offsets = mirrored_offsets(strands)
        assert len(offsets) == strands
        assert [o for o in offsets] == [-o for o in reversed(offsets)]
    with pytest.raises(ValueError):
        mirrored_offsets(0)


@pytest.mark.parametrize("strands", [3, 5, 6, 7, 10])
@pytest.mark.parametrize("seed", [20261128, 7, 1500])
def test_seed_ramp_is_one_centre_colour_with_mirrored_offsets(strands, seed):
    """The rule from pen-pixel-shop #1475: centre plus mirrored offsets."""
    ramp = seed_ramp(strands, seed)
    centre = seed_centre(seed)
    assert len(ramp) == strands
    for index in range(strands // 2):
        mirror = strands - 1 - index
        for axis in range(3):
            if axis == 0:
                near = _circular(centre[0], ramp[index][0])
                far = _circular(centre[0], ramp[mirror][0])
            else:
                near = ramp[index][axis] - centre[axis]
                far = ramp[mirror][axis] - centre[axis]
            assert near == pytest.approx(-far, abs=1e-12), (strands, seed, index, axis)
    if strands % 2:
        middle = strands // 2
        assert ramp[middle] == centre
    else:
        # The pinned even count puts the centre between the two middle strands.
        assert abs(ramp[strands // 2 - 1][0] - ramp[strands // 2][0]) > 0.0


@pytest.mark.parametrize("strands", [3, 6, 10])
def test_seed_ramp_steps_evenly_across_the_ribbon(strands):
    ramp = seed_ramp(strands, 20261128)
    for axis in range(3):
        values = [colour[axis] for colour in ramp]
        if axis == 0:
            steps = [_circular(values[i], values[i + 1]) for i in range(strands - 1)]
        else:
            steps = [values[i + 1] - values[i] for i in range(strands - 1)]
        assert all(step == pytest.approx(steps[0], abs=1e-12) for step in steps)


def test_seed_palette_is_repeatable_and_seed_dependent():
    assert colors_for("seed", 7, 20261128) == colors_for("seed", 7, 20261128)
    assert colors_for("seed", 7, 20261129) != colors_for("seed", 7, 20261128)
    assert colors_for("seed", 6, 20261128) != colors_for("seed", 6, 2702369556)


def test_seed_palette_hexes_follow_the_ramp_and_stay_in_range():
    for strands in (3, 6, 7, 10):
        colors = colors_for("seed", strands, 20261128)
        assert len(colors) == strands
        assert all(HEX.fullmatch(color) for color in colors)
        ramp = seed_ramp(strands, 20261128)
        for index, color in enumerate(colors):
            got, want = _hsv(color), ramp[index]
            assert _circular(want[0], got[0]) == pytest.approx(0.0, abs=0.01)
            assert got[1] == pytest.approx(want[1], abs=0.01)
            assert got[2] == pytest.approx(want[2], abs=0.01)
            assert 0.35 <= got[1] <= 1.0 and 0.4 <= got[2] <= 1.0


def test_seed_palette_outer_strands_are_the_farthest_from_the_centre():
    for seed in (20261128, 7, 1500):
        colors = [colour for colour in seed_ramp(6, seed)]
        centre = seed_centre(seed)
        reach = [abs(colour[1] - centre[1]) + abs(colour[2] - centre[2]) for colour in colors]
        assert reach[0] == reach[-1] > reach[1] == reach[-2] > reach[2] == reach[-3]


def test_first_and_last_colours_land_on_opposite_edges():
    svg, _counts, _warnings = render_ribbon(
        RenderRequest(seed=9, palette="rainbow", strands=4)
    )
    # Group ids are ``<1-based index>-<colour name>`` (#1480); sorting on the
    # index restores strand order 0..K-1.
    strokes = re.findall(r'<g id="(\d+)-[a-z][a-z0-9-]*"[^>]*stroke="(#[0-9a-f]{6})"', svg)
    strokes.sort(key=lambda item: int(item[0]))
    assert strokes[0][1] == colors_for("rainbow", 4, 9)[0]
    assert strokes[-1][1] == colors_for("rainbow", 4, 9)[-1]
    assert strokes[0][1] != strokes[-1][1]


def test_render_uses_the_mirrored_seed_order_end_to_end():
    """Strand 0 and strand K-1 are the two far sides of the same centre colour."""
    svg, _counts, _warnings = render_ribbon(
        RenderRequest(seed=20261128, palette="seed", strands=6)
    )
    # ``<1-based index>-hue-<k>`` ids (#1480): the seed palette names each
    # strand by its index, the hex still comes from the mirrored ramp.
    strokes = re.findall(r'<g id="(\d+)-hue-\d+"[^>]*stroke="(#[0-9a-f]{6})"', svg)
    strokes.sort(key=lambda item: int(item[0]))
    painted = [color for _index, color in strokes]
    assert painted == colors_for("seed", 6, 20261128)
    centre = seed_centre(20261128)
    outer = [_circular(centre[0], _hsv(color)[0]) for color in (painted[0], painted[-1])]
    assert outer[0] * outer[1] < 0.0, outer
    assert outer[0] == pytest.approx(-outer[1], abs=0.03), outer
