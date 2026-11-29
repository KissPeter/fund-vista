"""Ribbon collision contract: pinned radii, undo restamping, no move retry."""

from __future__ import annotations

import random

from backend.ribbon.collision import OccupancyGrid, _cell, clearance_radii, collision_discs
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
