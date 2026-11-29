"""Ribbon collision contract: pinned radii, undo restamping, no move retry."""

from __future__ import annotations

import math
import random

import pytest

from backend.ribbon.collision import (
    OccupancyGrid,
    _cell,
    _disc_offset_array,
    clearance_radii,
    collision_discs,
)
from backend.ribbon.geometry import MoveState, PathSample
from backend.ribbon.walk import candidate_moves, move_signature


def _sample(x: float, y: float) -> PathSample:
    return PathSample(x, y, 1.0, 0.0, 1.0, 0.0)


def test_three_pinned_radii_are_used_at_centre_and_both_edges():
    assert clearance_radii(10.0) == (10.0, 6.4, 16.4)
    discs = collision_discs(_sample(100, 200), 10.0)
    assert [disc[2] for disc in discs] == [16.4, 6.4, 6.4]
    # Heading +x has its normal along +y: edge discs sit above and below.
    assert discs[1][:2] == (100.0, 210.0)
    assert discs[2][:2] == (100.0, 190.0)


def test_undo_restores_cells_stamped_by_older_moves():
    grid = OccupancyGrid()
    first = [_sample(100, 100)]
    second = [_sample(102, 100)]
    first_id = grid.stamp(first, 0.0, 10.0, 96.0)
    key = _cell(100.0, 100.0)
    after_first = dict(grid.cells)
    second_id = grid.stamp(second, 100.0, 10.0, 96.0)
    assert grid.cells[key] == 100.0
    assert first_id == 0 and second_id == 1
    grid.undo(second_id)
    assert grid.cells == after_first
    grid.undo(first_id)
    assert grid.cells == {}


def test_undo_restores_ink_and_can_place_ignores_undone_ink():
    grid = OccupancyGrid()
    probe = [_sample(100, 100)]
    key = _cell(100.0, 100.0)
    move_id = grid.stamp(probe, 0.0, 10.0, 96.0)
    assert grid.ink[key[1], key[0]] == 0.0
    assert not grid.can_place(probe, 140.0, 10.0, 96.0)
    grid.undo(move_id)
    assert math.isnan(grid.ink[key[1], key[0]])
    assert grid.can_place(probe, 140.0, 10.0, 96.0)


def test_undo_restores_cells_restamped_within_one_move():
    grid = OccupancyGrid()
    probe = [_sample(100, 100)]
    restamped = [
        _sample(100, 100),
        PathSample(100.0, 100.0, 1.0, 0.0, 1.0, 10.0),
    ]
    assert grid.can_place(probe, 200.0, 10.0, 96.0)
    move_id = grid.stamp(restamped, 0.0, 10.0, 96.0)
    grid.undo(move_id)
    assert grid.cells == {}
    assert grid.can_place(probe, 200.0, 10.0, 96.0)


def test_recent_ink_is_ignored_but_old_ink_hits():
    grid = OccupancyGrid()
    grid.stamp([_sample(100, 100)], 0.0, 10.0, 96.0)
    probe = [_sample(100, 100)]
    # 1.4U = 134.4 units of grace: ink at arc_len 0 is recent at 100.
    assert grid.can_place(probe, 100.0, 10.0, 96.0)
    # At 140 the same ink is older than the grace window.
    assert not grid.can_place(probe, 140.0, 10.0, 96.0)


def test_just_undone_move_is_not_retried_from_the_same_state():
    state = MoveState(120.0, 240.0, 1, 1.0)
    rng = random.Random(7)
    blocked = set()
    moves = candidate_moves(rng, state, 6, blocked)
    undone = moves[0]
    original_signatures = {
        move_signature(move, state)
        for move in candidate_moves(random.Random(7), state, 6, set())
    }
    blocked.add(move_signature(undone, state))
    again = candidate_moves(random.Random(7), state, 6, blocked)
    assert move_signature(undone, state) in original_signatures
    assert move_signature(undone, state) not in {
        move_signature(move, state) for move in again
    }


@pytest.mark.parametrize("radius", [0.0, 0.9, 2.4, 5.0, 12.3])
@pytest.mark.parametrize("center", [(0.0, 0.0), (123.4, 456.7), (699.0, 989.0)])
def test_disc_offset_array_matches_disc_offsets_cell_for_cell(radius, center):
    grid = OccupancyGrid()
    base_x, base_y = _cell(*center)
    offsets = _disc_offset_array(round(radius, 3))
    actual = [(base_x + int(ox), base_y + int(oy)) for ox, oy in offsets.tolist()]
    assert actual == list(grid._iter_disc_cells(center[0], center[1], radius))
