"""Seeded ribbon random walk with backtracking and a hard CPU budget.

Each try has its own ``random.Random(seed + try_index)`` stream. Candidates
are built in a fixed weighted order and the first one that passes collision
wins. The longest completed path wins overall; ties go to the lowest try
index. A budget expiry or an exhausted undo cap returns the best path seen
so far instead of raising.

The vocabulary is straight, 90-degree turn, U-turn and diagonal sweep, in a
tight and a wide radius variant each; ``Twist`` and ``Pinch`` are the crossing
moves and only join the candidates when the request asks for crossings.

The budget is measured in thread CPU seconds, not wall seconds: a paused or
scheduled-out worker must not change which path a cached request gets.
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Sequence

from backend.cancel import check_cancel_sync
from backend.ribbon.collision import OccupancyGrid
from backend.ribbon.config import (
    ARC_RADIUS_MULTS,
    BACKTRACKS,
    CPU_BUDGET_S,
    MAX_TRIES,
    PITCH_UNITS,
    R_EDGE_FACTOR,
    STRAIGHT_MAX_UNITS,
    STRAIGHT_MIN_UNITS,
    SWEEP_LANES,
    UTURN_RADIUS_MULTS,
)
from backend.ribbon.geometry import (
    MOVE_ORDER,
    P,
    Arc,
    Diagonal,
    End,
    Move,
    MoveState,
    PathSample,
    Pinch,
    Straight,
    Twist,
    UTurn,
    diagonal,
    end_state,
    lattice_metrics,
    max_copy_shift,
    sample_centerline,
)

#: Fixed candidate weights. Higher wins; ties use the emission order, which is
#: how a sampled variant gets to compete with the pinned one.
#: The leading sweep and the arcs share the top weight: the emission order then
#: decides, so ``SWEEP_LEAD_CHANCE`` controls how often the ribbon changes lane
#: instead of turning. U-turns beat short straights so the walk spans the sheet.
WEIGHTS: dict[str, int] = {
    "sweep_lead": 52,
    "arc": 50,
    "arc_wide": 50,
    "uturn": 50,
    "uturn_wide": 50,
    "sweep": 18,
    "twist": 13,
    "pinch": 13,
    "straight": 10,
    "end": 4,
}

#: Crossings-off table: ``twist`` and ``pinch`` are not offered at all and their
#: share of the preference is redistributed over straight, arc, uturn and the
#: diagonal sweep, so a clean ribbon keeps the reach the crossing moves bought.
WEIGHTS_NO_CROSSINGS: dict[str, int] = {
    "sweep_lead": 54,
    "arc": 52,
    "arc_wide": 52,
    "uturn": 52,
    "uturn_wide": 52,
    "sweep": 19,
    "straight": 12,
    "end": 4,
}

#: Chance that the wide radius variant is offered before the pinned one. Both
#: are always offered, so this is a preference, not a gate.
WIDE_RADIUS_CHANCE = 0.25

#: Chance that the diagonal sweep is tried before any turn at this state.
SWEEP_LEAD_CHANCE = 0.30

#: Chance that a U-turn is tried before any 90 degree turn at this state.
UTURN_LEAD_CHANCE = 0.35

CROSSING_MOVES: frozenset[str] = frozenset({"twist", "pinch"})

#: Chance that the crossing moves join the candidates at one state when
#: crossings are on. They are cheap to place (the ribbon squeezes to a point),
#: so offering them at every state braids the whole ribbon into X's instead of
#: marking a few crossings in it.
CROSSING_CHANCE = 0.35

TARGET_MOVES = 40
MAX_MOVES_PER_TRY = 80
#: Rebranches attempted at one stuck state before the walk may collapse. The
#: undo cap ``BACKTRACKS`` still bounds the whole try.
STUCK_UNDOS = 3
#: Distinct stream per (seed, try): keeps try 1 of seed S and try 0 of S+1
#: from sharing the same random sequence.
SEED_STRIDE = MAX_TRIES + 1

#: Per-thread CPU clock. ``thread_time`` is available on the supported Unix
#: hosts; ``process_time`` is the portable fallback. Tests replace this alias
#: so budget expiry is deterministic and never depends on a wall clock.
_cpu_time = getattr(time, "thread_time", time.process_time)


@dataclass(frozen=True)
class WalkSpec:
    """Geometry-only request fields. No colour, paper or canvas input."""

    seed: int
    strands: int
    tries: int = 6
    pen_tip_mm: float = 1.0
    copies_per_strand: int = 2
    offset_mm: float = 0.5
    cpu_budget_s: float = CPU_BUDGET_S
    crossings: bool = False
    cancel: Callable[[], bool] | None = None

    def __post_init__(self) -> None:
        if not 1 <= self.tries <= MAX_TRIES:
            raise ValueError("tries must be between 1 and 12")
        if not isinstance(self.crossings, bool):
            raise ValueError("crossings must be a bool")


@dataclass(frozen=True)
class CommittedMove:
    """A move accepted by collision, with its centre-line samples."""

    move: Move
    state: MoveState
    samples: tuple[PathSample, ...]
    arc_len: float
    grid_id: int
    signature: str


@dataclass
class WalkResult:
    """Best path found, its arc length and partial-path status."""

    samples: list[PathSample] = field(default_factory=list)
    moves: tuple[CommittedMove, ...] = ()
    arc_length: float = 0.0
    try_index: int = 0
    complete: bool = False
    budget_reached: bool = False


def move_name(move: Move) -> str:
    """Stable candidate name (never derived from a set or a class repr)."""
    if isinstance(move, Straight):
        return "straight"
    if isinstance(move, Arc):
        return "arc_wide" if move.wide else "arc"
    if isinstance(move, UTurn):
        return "uturn_wide" if move.wide else "uturn"
    if isinstance(move, Diagonal):
        return "sweep"
    if isinstance(move, Twist):
        return "twist"
    if isinstance(move, Pinch):
        return "pinch"
    if isinstance(move, End):
        return "end"
    raise TypeError(f"unknown ribbon move {move!r}")


def move_signature(move: Move, state: MoveState) -> str:
    """State-qualified signature used to avoid retrying an undone move."""
    name = move_name(move)
    parts: list[str] = [name, f"{state.x:.3f}", f"{state.y:.3f}", str(state.heading),
                        f"{state.s:.3f}"]
    if isinstance(move, (Straight, Twist, Pinch)):
        parts.append(f"{move.length:.3f}")
    if isinstance(move, (Arc, UTurn)):
        parts += [f"{move.radius:.3f}", str(move.turn)]
    if isinstance(move, Diagonal):
        parts += [f"{move.radius:.3f}", str(move.lanes), str(move.turn), f"{move.run:.3f}"]
    if isinstance(move, Pinch):
        parts.append(f"{move.target:.3f}")
    return ":".join(parts)


def _start_state(
    rng: random.Random, strands: int,
    copies: int = 2, offset_mm: float = 0.5,
) -> MoveState:
    """Seeded start with room for the ribbon, its discs and every copy.

    The x band is centred so the walk begins with room to grow in both
    horizontal directions.
    """
    _pitch, half, _lattice = lattice_metrics(strands)
    margin = half + R_EDGE_FACTOR * PITCH_UNITS + max_copy_shift(copies, offset_mm) + 2.0
    span = 700.0 - 2.0 * margin
    x = margin + (0.25 + 0.5 * rng.random()) * span
    y = rng.uniform(margin, 990.0 - margin)
    return MoveState(round(x, 6), round(y, 6), rng.randrange(8), 1.0)


def candidate_moves(
    rng: random.Random, state: MoveState, strands: int, blocked: set[str],
    crossings: bool = False,
) -> list[Move]:
    """One candidate per move type, turn and radius, in the fixed weight order.

    ``crossings`` gates the ribbon-narrowing vocabulary: ``Twist`` and ``Pinch``
    MUST NOT be offered when it is false, and the weights then come from
    ``WEIGHTS_NO_CROSSINGS`` so the remaining moves absorb their preference.

    Ties in the weight table break on emission order, which is how the sampled
    variants (wide radius, leading sweep, pinch before twist) compete.
    """
    _pitch, _half, lattice = lattice_metrics(strands)
    raw: list[tuple[int, str, Move]] = []
    order = 0
    sweep_lead = rng.random() < SWEEP_LEAD_CHANCE
    if sweep_lead:
        lanes, sweep_sign = rng.choice(SWEEP_LANES), rng.choice((-1, 1))
        for turn in (sweep_sign, -sweep_sign):
            raw.append((order, "sweep_lead", diagonal(lattice, lanes, turn)))
            order += 1
    raw.append((order, "straight", Straight(round(rng.uniform(
        STRAIGHT_MIN_UNITS, STRAIGHT_MAX_UNITS), 3))))
    order += 1

    def arc_candidates() -> list[tuple[int, str, Move]]:
        nonlocal order
        sign = rng.choice((-1, 1))
        out: list[tuple[int, str, Move]] = []
        for multiplier in _ordered_mults(rng, ARC_RADIUS_MULTS):
            wide = multiplier > ARC_RADIUS_MULTS[0]
            for turn in (sign, -sign):
                out.append((order, "arc_wide" if wide else "arc",
                            Arc(lattice * multiplier, turn, wide)))
                order += 1
        return out

    def uturn_candidates() -> list[tuple[int, str, Move]]:
        nonlocal order
        sign = rng.choice((-1, 1))
        out: list[tuple[int, str, Move]] = []
        for multiplier in _ordered_mults(rng, UTURN_RADIUS_MULTS):
            wide = multiplier > UTURN_RADIUS_MULTS[0]
            for turn in (sign, -sign):
                out.append((order, "uturn_wide" if wide else "uturn",
                            UTurn(lattice * multiplier, turn, wide)))
                order += 1
        return out

    # Both turn kinds carry the same weight, so the emission order decides which
    # one the walk tries first. A U-turn folds the ribbon back one or two lanes
    # over, which is what sweeps the sheet; a 90 degree turn steers it.
    if rng.random() < UTURN_LEAD_CHANCE:
        raw += uturn_candidates() + arc_candidates()
    else:
        raw += arc_candidates() + uturn_candidates()
    if not sweep_lead:
        lanes, sweep_sign = rng.choice(SWEEP_LANES), rng.choice((-1, 1))
        for turn in (sweep_sign, -sweep_sign):
            raw.append((order, "sweep", diagonal(lattice, lanes, turn)))
            order += 1
    if crossings and rng.random() < CROSSING_CHANCE:
        twist = Twist(round(rng.uniform(2.0, 4.0), 3))
        pinch = Pinch(round(rng.uniform(3.0, 5.0), 3), round(rng.uniform(0.05, 0.60), 3))
        # Both carry the same weight, so the emission order decides. Whichever is
        # first usually fits the jam, so alternate: the pinch stays an extra
        # variation instead of dead code.
        if rng.random() < 0.5:
            raw += [(order, "twist", twist), (order + 1, "pinch", pinch)]
        else:
            raw += [(order, "pinch", pinch), (order + 1, "twist", twist)]
        order += 2
    raw.append((order, "end", End(1.5)))
    table = WEIGHTS if crossings else WEIGHTS_NO_CROSSINGS
    ordered = sorted(raw, key=lambda item: (-table[item[1]], item[0]))
    return [
        move for _order, name, move in ordered
        if name in MOVE_ORDER and move_signature(move, state) not in blocked
    ]


def _ordered_mults(rng: random.Random, mults: tuple[float, ...]) -> tuple[float, ...]:
    """Pinned radius first, unless the wide variant wins the sampled draw."""
    if mults[-1] > mults[0] and rng.random() < WIDE_RADIUS_CHANCE:
        return mults[::-1]
    return mults


def _concat_samples(moves: Sequence[CommittedMove]) -> list[PathSample]:
    return [sample for committed in moves for sample in committed.samples]


def _fits(
    grid: OccupancyGrid, move_samples: Sequence[PathSample], arc_len: float,
    half: float, lattice: float, copy_shift: float,
) -> bool:
    """Collision test with a sound early reject.

    ``can_place`` is a conjunction over samples, so failing on a subset proves
    the whole polyline fails. Long candidates (the wide radii and the sweeps)
    mostly fail in their first third, and probing every fourth sample plus the
    endpoint costs a quarter of the full test. An accepted move is still always
    checked sample by sample, so the safety contract is unchanged.
    """
    if len(move_samples) > 8:
        probe = list(move_samples[::4])
        if probe[-1] is not move_samples[-1]:
            probe.append(move_samples[-1])
        if not grid.can_place(probe, arc_len, half, lattice, copy_shift):
            return False
    return grid.can_place(move_samples, arc_len, half, lattice, copy_shift)


def _better(candidate: WalkResult, best: WalkResult) -> bool:
    if candidate.arc_length != best.arc_length:
        return candidate.arc_length > best.arc_length
    return candidate.try_index < best.try_index


def random_walk(spec: WalkSpec) -> WalkResult:
    """Run every try and return the winning path (possibly a partial path)."""
    _pitch, half, lattice = lattice_metrics(spec.strands)
    copy_shift = max_copy_shift(spec.copies_per_strand, spec.offset_mm)
    deadline = _cpu_time() + spec.cpu_budget_s
    best = WalkResult()

    for try_index in range(spec.tries):
        check_cancel_sync(spec.cancel, endpoint="ribbon", stage="walk_try")
        if _cpu_time() >= deadline:
            best.budget_reached = True
            break
        rng = random.Random(spec.seed * SEED_STRIDE + try_index)
        grid = OccupancyGrid()
        state = _start_state(rng, spec.strands, spec.copies_per_strand, spec.offset_mm)
        committed: list[CommittedMove] = []
        samples: list[PathSample] = []
        blocked: set[str] = set()
        arc_len = 0.0
        backtracks = 0
        stuck_undos = 0
        complete = False
        budget = False
        move_count = 0

        while move_count < MAX_MOVES_PER_TRY:
            check_cancel_sync(spec.cancel, endpoint="ribbon", stage="walk_move")
            if _cpu_time() >= deadline:
                budget = True
                break
            fitted = False
            for move in candidate_moves(rng, state, spec.strands, blocked, spec.crossings):
                name = move_name(move)
                if name == "end":
                    continue
                move_samples, next_state = sample_centerline(move, state)
                if not _fits(grid, move_samples, arc_len, half, lattice, copy_shift):
                    continue
                grid_id = grid.stamp(move_samples, arc_len, half, lattice)
                signature = move_signature(move, state)
                committed.append(CommittedMove(
                    move=move, state=state, samples=tuple(move_samples),
                    arc_len=arc_len, grid_id=grid_id, signature=signature,
                ))
                samples.extend(move_samples)
                arc_len += move_length_of(move)
                state = next_state
                move_count += 1
                fitted = True
                break
            if fitted:
                # One stuck state at a time: a commit, at any move count,
                # renews the rebranch budget. Without the reset here, a failed
                # End at the target would leave the counter at its cap and the
                # same deterministic End would be retried at the same state
                # until the try collapsed.
                stuck_undos = 0
                if move_count >= TARGET_MOVES:
                    if _try_end(
                        grid, state, arc_len, half, lattice,
                        committed, samples, blocked, copy_shift,
                    ):
                        complete = True
                        break
                    # Fall through to backtracking when End cannot be placed.
                else:
                    continue

            # Nothing fits. The path undoes its last few moves and tries a
            # different branch before it collapses: End is the last move of an
            # exhausted walk, not the answer to the first tight spot (F-011).
            if committed and backtracks < BACKTRACKS and stuck_undos < STUCK_UNDOS:
                stuck_undos += 1
            elif _try_end(
                grid, state, arc_len, half, lattice,
                committed, samples, blocked, copy_shift,
            ):
                complete = True
                break
            else:
                break
            last = committed.pop()
            grid.undo(last.grid_id)
            blocked.add(last.signature)
            state = last.state
            arc_len = last.arc_len
            samples = _concat_samples(committed)
            backtracks += 1

        result = WalkResult(
            samples=samples, moves=tuple(committed), arc_length=arc_len,
            try_index=try_index, complete=complete, budget_reached=budget,
        )
        if _better(result, best):
            best = result
        if budget:
            # A losing try may be the one that hit the deadline; the warning
            # belongs to the request even when its path is discarded.
            best.budget_reached = True
            break
    return best


def move_length_of(move: Move) -> float:
    """Arc length of a committed move (local alias keeps walk.py self-contained)."""
    from backend.ribbon.geometry import move_length

    return move_length(move)


def _try_end(
    grid: OccupancyGrid,
    state: MoveState,
    arc_len: float,
    half: float,
    lattice: float,
    committed: list[CommittedMove],
    samples: list[PathSample],
    blocked: set[str],
    copy_shift: float = 0.0,
) -> bool:
    """Commit a terminal End move when it fits, returning whether it was placed."""
    end = End(1.5)
    signature = move_signature(end, state)
    if signature in blocked:
        return False
    end_samples, _ = sample_centerline(end, state)
    if not _fits(grid, end_samples, arc_len, half, lattice, copy_shift):
        return False
    grid_id = grid.stamp(end_samples, arc_len, half, lattice)
    committed.append(CommittedMove(
        move=end, state=state, samples=tuple(end_samples),
        arc_len=arc_len, grid_id=grid_id, signature=signature,
    ))
    samples.extend(end_samples)
    return True
