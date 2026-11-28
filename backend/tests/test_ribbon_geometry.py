"""Ribbon geometry units: lattice, moves, offsets and canvas bounds."""

from __future__ import annotations

import math
import re

from backend.ribbon.collision import collision_discs
from backend.ribbon.config import CANVAS_UNITS, PITCH_MM, UNIT_MM
from backend.ribbon.geometry import (
    End,
    MoveState,
    Pinch,
    Straight,
    Twist,
    clamp_pinch,
    lattice_metrics,
    max_copy_shift,
    sample_centerline,
    strand_offset,
    strand_polylines,
)
from backend.ribbon.render import render_ribbon
from backend.ribbon.schemas import RenderRequest
from backend.ribbon.walk import WalkSpec, random_walk


def test_unit_conversion_and_lattice_metrics():
    assert UNIT_MM == 0.3
    assert CANVAS_UNITS == (700, 990)
    assert lattice_metrics(6)[1:] == (40.0, 96.0)
    assert lattice_metrics(10)[1:] == (72.0, 160.0)


def test_strand_offset_formula():
    pitch, _half, _lattice = lattice_metrics(6)
    assert strand_offset(0, 6, pitch, 1.0) == -2.5 * pitch
    assert strand_offset(5, 6, pitch, 1.0) == 2.5 * pitch
    assert strand_offset(3, 6, pitch, -1.0) == -strand_offset(3, 6, pitch, 1.0)


def test_twist_flips_side_and_end_collapses():
    state = MoveState(100, 100, 0, 1.0)
    twist, final = sample_centerline(Twist(4.0), state)
    pitch = PITCH_MM / UNIT_MM
    assert strand_offset(5, 6, pitch, twist[0].s) > 0
    assert strand_offset(5, 6, pitch, twist[-1].s) < 0
    assert final.s == -1.0
    end, final_end = sample_centerline(End(1.5), state)
    assert end[-1].s == 0.0 and final_end.s == 0.0
    assert strand_offset(5, 6, pitch, 0.0) == 0.0


def test_pinch_clamps_below_and_above():
    assert clamp_pinch(0.01) == 0.20
    assert clamp_pinch(0.99) == 0.45
    assert clamp_pinch(0.33) == 0.33
    samples, final = sample_centerline(Pinch(4.0, 0.9), MoveState(50, 50, 0))
    assert min(sample.s for sample in samples) == 0.45
    assert final.s == 1.0


def test_samples_are_at_most_two_units_apart():
    samples, _ = sample_centerline(Straight(10.0), MoveState(10, 10, 0))
    assert samples[0].arc_len == 0.0
    assert samples[-1].arc_len == 10.0
    assert all(0 < b.arc_len - a.arc_len <= 2.0 for a, b in zip(samples, samples[1:]))


def test_walk_samples_stay_inside_canvas():
    result = random_walk(WalkSpec(seed=20261128, strands=10, tries=2))
    assert result.samples
    width, height = CANVAS_UNITS
    for sample in result.samples:
        assert 0 <= sample.x <= width and 0 <= sample.y <= height


def test_copy_offsets_are_fixed_in_mm_and_do_not_enter_collision_discs():
    samples, _ = sample_centerline(Straight(10.0), MoveState(100, 100, 0))
    pitch = PITCH_MM / UNIT_MM
    lines = strand_polylines(samples, 6, pitch, copies=3, offset_mm=0.5)
    first = [float(pair.split(",")[1]) for pair in lines[0][0].split()]
    second = [float(pair.split(",")[1]) for pair in lines[0][1].split()]
    assert math.isclose(second[0] - first[0], 0.5 / UNIT_MM, abs_tol=1e-3)
    discs = collision_discs(samples[0], 40.0)
    assert len(discs) == 3
    assert discs[0][2] == 40.0 + 0.4 * pitch
    assert all(disc[2] == 0.4 * pitch for disc in discs[1:])


def test_max_copy_shift_is_the_outermost_fixed_mm_offset():
    assert max_copy_shift(1, 2.0) == 0.0
    assert max_copy_shift(4, 2.0) == 10.0
    assert max_copy_shift(2, 0.5) == 0.5 / 2 / UNIT_MM


def test_maximum_copies_and_offset_stay_inside_a4():
    """The verified seed 1500 case used to emit x=-1.331 with copies=4."""
    body = RenderRequest(
        seed=1500, palette="rainbow", strands=10, tries=1,
        copies_per_strand=4, offset_mm=2.0,
    )
    svg, counts, _warnings = render_ribbon(body)
    assert counts["strands"] == 10
    blocks = re.findall(r'<polyline points="([^"]+)"', svg)
    assert len(blocks) == 10 * 4
    for block in blocks:
        for pair in block.split():
            x, y = (float(value) for value in pair.split(","))
            assert 0.0 <= x <= 700.0, (x, y)
            assert 0.0 <= y <= 990.0, (x, y)
