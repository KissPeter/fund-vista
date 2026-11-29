"""Ribbon geometry units: lattice, moves, offsets and canvas bounds."""

from __future__ import annotations

import math
import re

import pytest

from backend.ribbon.collision import collision_discs
from backend.ribbon.config import CANVAS_UNITS, PITCH_MM, SWEEP_LANES, UNIT_MM
from backend.ribbon.geometry import (
    HEADINGS,
    Arc,
    Diagonal,
    End,
    MoveState,
    Pinch,
    Straight,
    Twist,
    UTurn,
    clamp_pinch,
    diagonal,
    diagonal_displacement,
    diagonal_run,
    end_state,
    lattice_metrics,
    max_copy_shift,
    move_length,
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


def test_heading_frame_is_eight_steps_and_keeps_the_axis_vectors():
    """The 45-degree frame must not move the four axis headings (F-011)."""
    assert len(HEADINGS) == 8
    for index, axis in enumerate(((1.0, 0.0), (0.0, 1.0), (-1.0, 0.0), (0.0, -1.0))):
        assert HEADINGS[2 * index] == axis
    assert all(abs(math.hypot(dx, dy) - 1.0) < 1e-12 for dx, dy in HEADINGS)
    root = math.sqrt(2.0) / 2.0
    assert HEADINGS[1] == (root, root)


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


def test_wider_arc_and_uturn_radii_turn_the_same_amount():
    """The wide variants keep the pinned turn angle, only the radius grows."""
    _pitch, _half, lattice = lattice_metrics(6)
    for multiplier, wide in ((1.0, False), (2.0, True)):
        for turn in (-1, 1):
            state = MoveState(400.0, 400.0, 0, 1.0)
            move = Arc(lattice * multiplier, turn, wide)
            after = end_state(move, state)
            assert after.heading == (0 + turn * 2) % 8
            assert math.isclose(
                math.dist((state.x, state.y), (after.x, after.y)),
                lattice * multiplier * math.sqrt(2.0), rel_tol=1e-9)
            assert move_length(move) == lattice * multiplier * math.pi / 2
    for multiplier, wide in ((0.5, False), (1.0, True)):
        state = MoveState(400.0, 400.0, 0, 1.0)
        move = UTurn(lattice * multiplier, 1, wide)
        after = end_state(move, state)
        assert after.heading == 4
        # A U-turn ends 2R sideways of the entry heading, still facing forward.
        assert math.isclose(after.x, state.x, abs_tol=1e-6)
        assert math.isclose(after.y, state.y + 2 * lattice * multiplier, abs_tol=1e-6)
        assert move_length(move) == lattice * multiplier * math.pi
    # The pinned defaults are unchanged: tight arc = lattice, tight U-turn = half.
    assert Arc(lattice, 1).radius == lattice and not Arc(lattice, 1).wide
    assert UTurn(lattice / 2, 1).radius == lattice / 2 and not UTurn(lattice / 2, 1).wide


def test_diagonal_run_is_the_length_that_closes_the_lane_shift():
    _pitch, _half, lattice = lattice_metrics(6)
    for lanes in SWEEP_LANES:
        run = diagonal_run(lattice, lanes, lattice)
        assert run > 0.0
        _forward, lateral = diagonal_displacement(Diagonal(lattice, lanes, 1, run))
        assert math.isclose(lateral, lanes * lattice, rel_tol=1e-9)
    # A bend that already overshoots the demanded shift is refused, not faked.
    try:
        diagonal_run(400.0, 1, lattice)
    except ValueError:
        pass
    else:
        raise AssertionError("an oversized diagonal bend must raise")
    for bad in ((0.0, 1, lattice), (lattice, 0, lattice), (lattice, 1, 0.0)):
        try:
            diagonal_run(*bad)
        except ValueError:
            continue
        raise AssertionError(f"diagonal_run accepted {bad}")


def test_diagonal_sweep_shifts_by_one_and_two_lanes_and_keeps_the_heading():
    _pitch, _half, lattice = lattice_metrics(6)
    for lanes in SWEEP_LANES:
        for turn in (-1, 1):
            for heading in range(8):
                state = MoveState(321.5, 456.25, heading, 1.0)
                move = diagonal(lattice, lanes, turn)
                after = end_state(move, state)
                # The sweep leaves along the entry heading again.
                assert after.heading == heading, (lanes, turn, heading)
                assert after.s == 1.0
                cos, sin = HEADINGS[heading]
                forward, lateral = diagonal_displacement(move)
                assert math.isclose(after.x, state.x + forward * cos - lateral * sin, abs_tol=1e-5)
                assert math.isclose(after.y, state.y + forward * sin + lateral * cos, abs_tol=1e-5)
                # Lateral shift in the entry frame is exactly the lane demand.
                relative = (after.x - state.x, after.y - state.y)
                sideways = -relative[0] * sin + relative[1] * cos
                assert math.isclose(sideways, turn * lanes * lattice, abs_tol=1e-5)
                assert lanes * lattice - 1.0 < abs(sideways) < lanes * lattice + 1.0


def test_diagonal_sweep_samples_are_continuous_and_unit_tangent():
    _pitch, _half, lattice = lattice_metrics(6)
    for turn in (-1, 1):
        for heading in (0, 1, 3, 6):
            move = diagonal(lattice, 2, turn)
            samples, after = sample_centerline(move, MoveState(250.0, 500.0, heading, 1.0))
            assert samples[0].arc_len == 0.0
            assert math.isclose(samples[-1].arc_len, move_length(move), rel_tol=1e-12)
            assert all(b.arc_len > a.arc_len for a, b in zip(samples, samples[1:]))
            assert all(math.dist((a.x, a.y), (b.x, b.y)) <= 2.0 + 1e-9
                       for a, b in zip(samples, samples[1:]))
            assert all(abs(math.hypot(q.dx, q.dy) - 1.0) < 1e-12 for q in samples)
            assert all(q.s == 1.0 for q in samples)
            assert math.dist((samples[-1].x, samples[-1].y), (after.x, after.y)) < 1e-5
            # The entry and exit tangents are the same heading direction.
            cos, sin = HEADINGS[heading]
            assert math.isclose(samples[-1].dx, cos, abs_tol=1e-9)
            assert math.isclose(samples[-1].dy, sin, abs_tol=1e-9)


def test_diagonal_polylines_stay_on_the_sheet_and_keep_the_copy_spacing():
    _pitch, half, lattice = lattice_metrics(6)
    move = diagonal(lattice, 2, 1)
    samples, _ = sample_centerline(move, MoveState(250.0, 500.0, 2, 1.0))
    lines = strand_polylines(samples, 6, _pitch, copies=2, offset_mm=0.5)
    assert len(lines) == 6 and all(len(row) == 2 for row in lines)
    first = [tuple(float(v) for v in pair.split(",")) for pair in lines[0][0].split()]
    second = [tuple(float(v) for v in pair.split(",")) for pair in lines[0][1].split()]
    assert math.dist(first[0], second[0]) == pytest.approx(0.5 / UNIT_MM, abs=1e-3)
    for line in first:
        assert half <= line[0] <= CANVAS_UNITS[0] - half
        assert half <= line[1] <= CANVAS_UNITS[1] - half


def test_diagonal_is_a_walk_move_so_it_stays_in_the_source_version():
    """The cache key hashes the algorithm modules; Diagonal must be reachable."""
    from backend.ribbon.geometry import MOVE_ORDER, geometry_source_version

    assert "sweep" in MOVE_ORDER and "sweep_lead" in MOVE_ORDER
    assert len(geometry_source_version()) == 12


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
    for crossings in (False, True):
        body = RenderRequest(
            seed=1500, palette="rainbow", strands=10, tries=1,
            copies_per_strand=4, offset_mm=2.0, crossings=crossings,
        )
        svg, counts, _warnings = render_ribbon(body)
        assert counts["strands"] == 10
        blocks = re.findall(r'<polyline points="([^"]+)"', svg)
        assert len(blocks) == 10 * 4
        for block in blocks:
            for pair in block.split():
                x, y = (float(value) for value in pair.split(","))
                assert 0.0 <= x <= 700.0, (crossings, x, y)
                assert 0.0 <= y <= 990.0, (crossings, x, y)
