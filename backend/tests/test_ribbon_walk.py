"""Ribbon walk: determinism, collision safety, caps and budget policy."""

from __future__ import annotations

import random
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


def _expected_radii(primaries_wide: bool, mults: tuple[float, ...], lattice: float) -> list[float]:
    """The sampled multiplier leads for both signs, the pinned one follows."""
    primary, fallback = (mults[1], mults[0]) if primaries_wide else (mults[0], mults[1])
    return [lattice * primary, lattice * primary, lattice * fallback, lattice * fallback]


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

    def fake_candidates(_rng, _state, _strands, _blocked, crossings=False):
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


def test_a_stuck_walk_rebranches_before_it_collapses(monkeypatch):
    """End is the last move of an exhausted walk, not the first stuck answer."""
    from backend.ribbon import walk as walk_module
    from backend.ribbon.geometry import MoveState

    assert walk_module.STUCK_UNDOS == 3
    monkeypatch.setattr(walk_module, "MAX_MOVES_PER_TRY", 12)
    monkeypatch.setattr(walk_module, "_start_state",
                        lambda *_args, **_kwargs: MoveState(350.0, 500.0, 0, 1.0))
    end_attempts: list[bool] = []
    undos: list[int] = []
    calls = {"n": 0}
    real_undo = walk_module.OccupancyGrid.undo

    def fake_candidates(_rng, state, _strands, blocked, crossings=False):
        calls["n"] += 1
        # Jam the walk on every third state, and honour the blocked set the way
        # the real generator does: an undone move is never offered again.
        move = Straight(4.0) if calls["n"] % 3 else Straight(5000.0)
        if walk_module.move_signature(move, state) in blocked:
            return []
        return [move]

    def counting_end(*_args):
        end_attempts.append(True)
        return False

    def counting_undo(self, move_id):
        undos.append(move_id)
        return real_undo(self, move_id)

    monkeypatch.setattr(walk_module, "candidate_moves", fake_candidates)
    monkeypatch.setattr(walk_module, "_try_end", counting_end)
    monkeypatch.setattr(walk_module.OccupancyGrid, "undo", counting_undo)
    result = random_walk(WalkSpec(seed=5, strands=6, tries=1))
    # The two stuck states undid the last moves first; only then the collapse.
    assert undos == [1, 0], undos
    assert len(end_attempts) == 1
    assert result.complete is False
    assert result.moves == ()


def test_failed_end_at_the_target_renews_the_stuck_budget(monkeypatch):
    """A commit at or past TARGET_MOVES resets the stuck counter, so a failed
    End is followed by a rebranch and never retried at the same state."""
    from backend.ribbon import walk as walk_module
    from backend.ribbon.geometry import MoveState

    monkeypatch.setattr(walk_module, "TARGET_MOVES", 2)
    monkeypatch.setattr(walk_module, "MAX_MOVES_PER_TRY", 12)
    monkeypatch.setattr(walk_module, "_start_state",
                        lambda *_args, **_kwargs: MoveState(350.0, 500.0, 0, 1.0))
    events: list[str] = []
    calls = {"n": 0}
    real_undo = walk_module.OccupancyGrid.undo

    def fake_candidates(_rng, state, _strands, blocked, crossings=False):
        calls["n"] += 1
        # Offer the first move the walk has not blocked at this state, so an
        # undone branch is never offered again, the way the real generator does.
        for extra in range(64):
            move = Straight(4.0 + extra / 1000.0)
            if walk_module.move_signature(move, state) not in blocked:
                return [move]
        return []

    def counting_end(*_args):
        events.append("end")
        return False

    def counting_undo(self, move_id):
        events.append("undo")
        return real_undo(self, move_id)

    monkeypatch.setattr(walk_module, "candidate_moves", fake_candidates)
    monkeypatch.setattr(walk_module, "_try_end", counting_end)
    monkeypatch.setattr(walk_module.OccupancyGrid, "undo", counting_undo)
    random_walk(WalkSpec(seed=5, strands=6, tries=1))
    # Without the reset the walk collapses after one capped stuck stretch and
    # the last End is retried at the same state: 4 ends, 3 undos, ends 7 and 8
    # back to back. With it every End attempt is followed by a rebranching
    # undo, and the undo budget outlives STUCK_UNDOS because commits renew it.
    assert events.count("end") == events.count("undo"), events
    assert events.count("undo") > walk_module.STUCK_UNDOS, events
    assert all(
        events[i - 1] == "undo" for i, e in enumerate(events) if e == "end" and i
    ), events


def test_crossings_off_never_offers_a_narrowing_move():
    from backend.ribbon import walk as walk_module
    from backend.ribbon.geometry import Diagonal, MoveState

    for draw in range(80):
        state = MoveState(300.0 + draw, 400.0, draw % 8, 1.0)
        offered = walk_module.candidate_moves(random.Random(draw), state, 6, set(), False)
        names = {walk_module.move_name(move) for move in offered}
        assert not names & walk_module.CROSSING_MOVES, names
        # The diagonal sweep replaces the gated escapes in the clean vocabulary.
        assert any(isinstance(move, Diagonal) for move in offered), names
    # The default argument is the clean ribbon.
    names = {walk_module.move_name(move) for move in walk_module.candidate_moves(
        random.Random(1), MoveState(300.0, 400.0, 0), 6, set())}
    assert not names & walk_module.CROSSING_MOVES


def test_crossings_on_offers_both_narrowing_moves():
    from backend.ribbon import walk as walk_module
    from backend.ribbon.geometry import MoveState, Pinch, Twist

    twist_states = pinch_states = 0
    for draw in range(80):
        offered = walk_module.candidate_moves(
            random.Random(draw), MoveState(300.0, 400.0, draw % 8, 1.0), 6, set(), True)
        names = {walk_module.move_name(move) for move in offered}
        twist_states += "twist" in names
        pinch_states += "pinch" in names
    # ``CROSSING_CHANCE`` samples them, so they must be common but not certain.
    assert 10 < twist_states < 80 and 10 < pinch_states < 80, (twist_states, pinch_states)
    kinds = set()
    for draw in range(80):
        kinds |= {type(move) for move in walk_module.candidate_moves(
            random.Random(draw), MoveState(300.0, 400.0, 0), 6, set(), True)}
    assert Twist in kinds and Pinch in kinds


def test_crossings_off_table_covers_every_candidate_it_emits():
    """``candidate_moves`` looks the weight up by name, so a gap would raise."""
    from backend.ribbon import walk as walk_module
    from backend.ribbon.geometry import MOVE_ORDER, MoveState

    assert not set(walk_module.WEIGHTS_NO_CROSSINGS) & walk_module.CROSSING_MOVES
    redistributed = set(walk_module.WEIGHTS_NO_CROSSINGS) | walk_module.CROSSING_MOVES
    assert redistributed == set(walk_module.WEIGHTS)
    assert set(walk_module.WEIGHTS) <= set(MOVE_ORDER)
    for crossings in (False, True):
        for draw in range(40):
            state = MoveState(300.0 + draw, 400.0, draw % 8, 1.0)
            offered = walk_module.candidate_moves(
                random.Random(draw), state, 6, set(), crossings)
            assert offered, (draw, crossings)
            assert {walk_module.move_name(move) for move in offered} <= set(MOVE_ORDER)


def test_walk_without_crossings_commits_no_narrowing_move():
    from backend.ribbon import walk as walk_module

    result = random_walk(WalkSpec(seed=20261128, strands=6, tries=1, crossings=False))
    names = {walk_module.move_name(committed.move) for committed in result.moves}
    assert not names & walk_module.CROSSING_MOVES, names
    assert result.arc_length > 200.0


def test_a_committed_twist_still_flips_the_strand_order():
    """The X crossing survives the walk: the twist mirrors the strand sides."""
    from backend.ribbon import walk as walk_module
    from backend.ribbon.geometry import lattice_metrics, strand_offset

    result = random_walk(WalkSpec(seed=20261128, strands=6, tries=2, crossings=True))
    names = [walk_module.move_name(committed.move) for committed in result.moves]
    assert "twist" in names and "pinch" in names, names
    pitch, _half, _lattice = lattice_metrics(6)
    twist = next(c for c in result.moves if walk_module.move_name(c.move) == "twist")
    assert twist.samples[-1].s == -1.0
    assert strand_offset(5, 6, pitch, twist.samples[-1].s) < 0.0
    assert strand_offset(5, 6, pitch, twist.samples[0].s) > 0.0
    pinch = next(c for c in result.moves if walk_module.move_name(c.move) == "pinch")
    # The pinch narrows and opens again without swapping the sides.
    assert abs(pinch.samples[-1].s) == pytest.approx(1.0, abs=1e-6)
    assert strand_offset(5, 6, pitch, pinch.samples[0].s) * strand_offset(
        5, 6, pitch, pinch.samples[-1].s) > 0.0


def test_the_sampled_radius_variant_leads_sometimes():
    from backend.ribbon import walk as walk_module
    from backend.ribbon.config import ARC_RADIUS_MULTS, UTURN_RADIUS_MULTS
    from backend.ribbon.geometry import Arc, MoveState, UTurn, lattice_metrics

    _pitch, _half, lattice = lattice_metrics(6)
    lead_wide_arcs = 0
    leads: set[tuple[float, float]] = set()
    for draw in range(80):
        offered = walk_module.candidate_moves(
            random.Random(draw), MoveState(300.0, 400.0, draw % 8, 1.0), 6, set(), False)
        arcs = [move for move in offered if isinstance(move, Arc)]
        uturns = [move for move in offered if isinstance(move, UTurn)]
        assert [round(m.radius, 6) for m in arcs] == _expected_radii(
            arcs[0].wide, ARC_RADIUS_MULTS, lattice)
        assert [round(m.radius, 6) for m in uturns] == _expected_radii(
            uturns[0].wide, UTURN_RADIUS_MULTS, lattice)
        assert {move.wide for move in arcs} == {False, True}
        assert {move.wide for move in uturns} == {False, True}
        lead_wide_arcs += arcs[0].wide
        leads.add((arcs[0].wide, uturns[0].wide))
    assert 0 < lead_wide_arcs < 80, lead_wide_arcs
    assert leads == {(False, False), (False, True), (True, False), (True, True)}, leads


def test_diagonal_sweep_is_offered_with_one_or_two_lanes():
    from backend.ribbon import walk as walk_module
    from backend.ribbon.config import SWEEP_LANES
    from backend.ribbon.geometry import Diagonal, MoveState, lattice_metrics

    _pitch, _half, lattice = lattice_metrics(6)
    lanes_seen: set[int] = set()
    leads = 0
    for draw in range(80):
        offered = walk_module.candidate_moves(
            random.Random(draw), MoveState(300.0, 400.0, draw % 8, 1.0), 6, set(), False)
        sweeps = [move for move in offered if isinstance(move, Diagonal)]
        assert len(sweeps) == 2, sweeps
        assert {move.turn for move in sweeps} == {-1, 1}
        assert {move.radius for move in sweeps} == {lattice}
        lanes_seen.update(move.lanes for move in sweeps)
        leads += walk_module.move_name(offered[0]) == "sweep"
    assert lanes_seen == set(SWEEP_LANES)
    assert 0 < leads < 80, leads


def test_the_coarse_probe_never_changes_a_commit_decision(monkeypatch):
    """``_fits`` may reject early, but an accepted move is always fully checked."""
    from backend.ribbon import walk as walk_module
    from backend.ribbon.geometry import MoveState, Straight, sample_centerline

    checks: list[int] = []
    real_can_place = OccupancyGrid.can_place

    def recording_can_place(self, samples, *args, **kwargs):
        checks.append(len(samples))
        return real_can_place(self, samples, *args, **kwargs)

    monkeypatch.setattr(OccupancyGrid, "can_place", recording_can_place)
    grid = OccupancyGrid()
    samples, _ = sample_centerline(Straight(200.0), MoveState(300.0, 400.0, 0))
    checks.clear()
    assert walk_module._fits(grid, samples, 0.0, 40.0, 96.0, 0.833) is True
    # Accepted: a cheap probe first and then every sample.
    assert len(samples) in checks and min(checks) < len(samples), checks

    grid.stamp(samples, 0.0, 40.0, 96.0)
    checks.clear()
    # The same polyline far along the path collides with the older ink.
    assert walk_module._fits(grid, samples, 5000.0, 40.0, 96.0, 0.833) is False
    assert max(checks) < len(samples), checks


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

    def fake_candidates(_rng, _move_state, _strands, _blocked, crossings=False):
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
