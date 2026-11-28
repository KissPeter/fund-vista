"""Ribbon walk: determinism, collision safety, caps and budget policy."""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from backend.cancel import ClientCancelled
from backend.ribbon.collision import OccupancyGrid
from backend.ribbon.config import BACKTRACKS
from backend.ribbon.geometry import Straight
from backend.ribbon.render import render_ribbon
from backend.ribbon.schemas import RenderRequest
from backend.ribbon.walk import WalkResult, WalkSpec, _better, random_walk


def _coords(result):
    return [(round(s.x, 6), round(s.y, 6), round(s.s, 6)) for s in result.samples]


def test_same_seed_gives_identical_polylines():
    first = random_walk(WalkSpec(seed=1234, strands=6))
    second = random_walk(WalkSpec(seed=1234, strands=6))
    assert _coords(first) == _coords(second)
    assert first.arc_length == second.arc_length


def test_different_seed_gives_a_different_path():
    first = random_walk(WalkSpec(seed=1234, strands=6))
    second = random_walk(WalkSpec(seed=1235, strands=6))
    assert _coords(first) != _coords(second)


def test_committed_moves_do_not_collide():
    from backend.ribbon.geometry import lattice_metrics

    result = random_walk(WalkSpec(seed=20261128, strands=6, tries=2))
    assert len(result.moves) > 1
    pitch, half, lattice = lattice_metrics(6)
    del pitch
    for later in result.moves:
        grid = OccupancyGrid()
        for earlier in result.moves:
            if earlier is later or earlier.arc_len >= later.arc_len:
                continue
            grid.stamp(earlier.samples, earlier.arc_len, half, lattice)
        assert grid.can_place(later.samples, later.arc_len, half, lattice)


def test_backtracks_are_capped(monkeypatch):
    from backend.ribbon import walk as walk_module
    from backend.ribbon.collision import OccupancyGrid

    cap = 2
    monkeypatch.setattr(walk_module, "BACKTRACKS", cap)
    monkeypatch.setattr(walk_module, "MAX_MOVES_PER_TRY", 8)
    undone: list[int] = []
    real_undo = OccupancyGrid.undo

    def counting_undo(self, move_id):
        undone.append(move_id)
        return real_undo(self, move_id)

    monkeypatch.setattr(OccupancyGrid, "undo", counting_undo)

    calls = {"n": 0}

    def fake_candidates(_rng, _state, _strands, _blocked):
        calls["n"] += 1
        n = calls["n"]
        # Valid on even-numbered calls, deliberately unplaceable otherwise.
        if n <= 2 or n % 2 == 0:
            return [Straight(4.0 + n / 1000)]
        return [Straight(5000.0)]

    monkeypatch.setattr(walk_module, "candidate_moves", fake_candidates)
    monkeypatch.setattr(walk_module, "_try_end", lambda *_args: False)
    result = random_walk(WalkSpec(seed=5, strands=6, tries=1))
    assert len(undone) == cap
    assert len(result.moves) == 2
    assert BACKTRACKS == 60


def test_longest_path_wins_and_ties_go_to_lowest_try_index():
    assert _better(WalkResult(arc_length=10.0, try_index=3),
                   WalkResult(arc_length=9.0, try_index=0))
    assert not _better(WalkResult(arc_length=9.0, try_index=0),
                       WalkResult(arc_length=10.0, try_index=3))
    assert _better(WalkResult(arc_length=10.0, try_index=0),
                   WalkResult(arc_length=10.0, try_index=2))
    assert not _better(WalkResult(arc_length=10.0, try_index=2),
                       WalkResult(arc_length=10.0, try_index=0))


def test_budget_expiry_returns_best_path_with_warning(monkeypatch):
    """Expiry in the winning try survives into the render's warnings."""
    from backend.ribbon import walk as walk_module

    ticks = iter([0.0, 0.0, 20.0])
    monkeypatch.setattr(walk_module, "_cpu_time", lambda: next(ticks, 20.0))
    result = random_walk(WalkSpec(seed=77, strands=6, tries=1))
    assert result.budget_reached is True
    assert result.samples == []

    # Pin the warning on the real render path, not just on a helper stub.
    from backend.ribbon import render as render_module
    monkeypatch.setattr(render_module, "random_walk", lambda _spec: result)
    _svg, counts, warnings = render_ribbon(RenderRequest(seed=77))
    assert counts["samples"] == len(result.samples)
    assert "time_budget_reached" in warnings
    assert "walk_incomplete" in warnings


def test_budget_expiry_in_a_losing_try_still_warns(monkeypatch):
    """The deadline can expire in a discarded try; the warning must survive."""
    from backend.ribbon import walk as walk_module

    state = {"try": 0, "try_candidates": 0}
    real_start = walk_module._start_state

    def counting_start(rng, strands, copies=2, offset_mm=0.5):
        state["try"] += 1
        state["try_candidates"] = 0
        return real_start(rng, strands, copies, offset_mm)

    def fake_candidates(_rng, _move_state, _strands, _blocked):
        state["try_candidates"] += 1
        return [Straight(4.0 if state["try"] == 1 else 5000.0)]

    def clock():
        # Try 0 has already won; the deadline fires on the first checkpoint
        # inside try 1, whose shorter path must not erase the warning.
        return 20.0 if state["try"] >= 2 else 0.0

    monkeypatch.setattr(walk_module, "_start_state", counting_start)
    monkeypatch.setattr(walk_module, "candidate_moves", fake_candidates)
    monkeypatch.setattr(walk_module, "_cpu_time", clock)

    best = random_walk(WalkSpec(seed=77, strands=6, tries=2))
    assert best.try_index == 0
    assert best.arc_length > 0.0
    assert best.budget_reached is True


def test_budget_never_consults_the_wall_clock(monkeypatch):
    from backend.ribbon import walk as walk_module

    def no_wall_clock():
        raise AssertionError("the walk must not read a wall clock")

    ticks = iter([0.0, 20.0])
    monkeypatch.setattr(walk_module, "time", SimpleNamespace(monotonic=no_wall_clock))
    monkeypatch.setattr(walk_module, "_cpu_time", lambda: next(ticks, 20.0))
    result = random_walk(WalkSpec(seed=78, strands=6, tries=2))
    assert result.budget_reached is True


def test_cancel_callback_stops_the_walk_between_moves():
    seen = {"n": 0}

    def cancel():
        seen["n"] += 1
        return seen["n"] >= 3

    with pytest.raises(ClientCancelled) as caught:
        random_walk(WalkSpec(seed=5, strands=6, tries=2, cancel=cancel))
    assert caught.value.stage in ("walk_try", "walk_move")
    assert seen["n"] >= 3


@pytest.mark.perf
def test_twelve_try_render_finishes_inside_the_cpu_budget():
    started = time.monotonic()
    _svg, counts, warnings = render_ribbon(RenderRequest(seed=20261128, tries=12))
    elapsed = time.monotonic() - started
    assert elapsed < 20.0
    assert counts["samples"] > 0
    assert "time_budget_reached" not in warnings
