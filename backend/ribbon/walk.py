"""Seeded ribbon random walk with backtracking and a hard CPU budget.

Each try has its own ``random.Random(seed + try_index)`` stream. Candidates
are built in a fixed weighted order and the first one that passes collision
wins. The longest completed path wins overall; ties go to the lowest try
index. A budget expiry or an exhausted undo cap returns the best path seen
so far instead of raising.
"""

from __future__ import annotations

import random
import time
from dataclasses import dataclass, field
from typing import Sequence

from backend.ribbon.collision import OccupancyGrid
from backend.ribbon.config import BACKTRACKS, CPU_BUDGET_S, MAX_TRIES
from backend.ribbon.geometry import (
    MOVE_ORDER,
    P,
    Arc,
    End,
    Move,
    MoveState,
    PathSample,
    Pinch,
    Straight,
    Twist,
    UTurn,
    end_state,
    lattice_metrics,
    sample_centerline,
)

#: Fixed candidate weights. Higher wins; ties use ``MOVE_ORDER``.
WEIGHTS: dict[str, int] = {
    "straight": 50,
    "arc": 20,
    "uturn": 10,
    "twist": 8,
    "pinch": 8,
    "end": 4,
}

TARGET_MOVES = 40
MAX_MOVES_PER_TRY = 80
#: Distinct stream per (seed, try): keeps try 1 of seed S and try 0 of S+1
#: from sharing the same random sequence.
SEED_STRIDE = MAX_TRIES + 1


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

    def __post_init__(self) -> None:
        if not 1 <= self.tries <= MAX_TRIES:
            raise ValueError("tries must be between 1 and 12")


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
        return "arc"
    if isinstance(move, UTurn):
        return "uturn"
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
    if isinstance(move, Pinch):
        parts.append(f"{move.target:.3f}")
    return ":".join(parts)


def _start_state(rng: random.Random, strands: int) -> MoveState:
    """Seeded start with enough margin for the widest collision disc."""
    _pitch, half, _lattice = lattice_metrics(strands)
    margin = half + 4.8 * 0.4 / 0.3 + 2.0
    x = rng.uniform(margin, 700.0 - margin)
    y = rng.uniform(margin, 990.0 - margin)
    return MoveState(round(x, 6), round(y, 6), rng.randrange(4), 1.0)


def candidate_moves(
    rng: random.Random, state: MoveState, strands: int, blocked: set[str]
) -> list[Move]:
    """One candidate per move type, ordered by the fixed weight table."""
    _pitch, _half, lattice = lattice_metrics(strands)
    raw: list[tuple[int, str, Move]] = [
        (0, "straight", Straight(round(rng.uniform(1.0, 4.0), 3))),
        (1, "arc", Arc(lattice, rng.choice((-1, 1)))),
        (2, "uturn", UTurn(lattice / 2, rng.choice((-1, 1)))),
        (3, "twist", Twist(round(rng.uniform(2.0, 4.0), 3))),
        (4, "pinch", Pinch(round(rng.uniform(3.0, 5.0), 3),
                          round(rng.uniform(0.05, 0.60), 3))),
        (5, "end", End(1.5)),
    ]
    ordered = sorted(raw, key=lambda item: (-WEIGHTS[item[1]], item[0]))
    return [
        move for _index, name, move in ordered
        if name in MOVE_ORDER and move_signature(move, state) not in blocked
    ]


def _concat_samples(moves: Sequence[CommittedMove]) -> list[PathSample]:
    return [sample for committed in moves for sample in committed.samples]


def _better(candidate: WalkResult, best: WalkResult) -> bool:
    if candidate.arc_length != best.arc_length:
        return candidate.arc_length > best.arc_length
    return candidate.try_index < best.try_index


def random_walk(spec: WalkSpec) -> WalkResult:
    """Run every try and return the winning path (possibly a partial path)."""
    _pitch, half, lattice = lattice_metrics(spec.strands)
    deadline = time.monotonic() + spec.cpu_budget_s
    best = WalkResult()

    for try_index in range(spec.tries):
        if time.monotonic() >= deadline:
            best.budget_reached = True
            break
        rng = random.Random(spec.seed * SEED_STRIDE + try_index)
        grid = OccupancyGrid()
        state = _start_state(rng, spec.strands)
        committed: list[CommittedMove] = []
        samples: list[PathSample] = []
        blocked: set[str] = set()
        arc_len = 0.0
        backtracks = 0
        complete = False
        budget = False
        move_count = 0

        while move_count < MAX_MOVES_PER_TRY:
            if time.monotonic() >= deadline:
                budget = True
                break
            fitted = False
            for move in candidate_moves(rng, state, spec.strands, blocked):
                name = move_name(move)
                if name == "end":
                    continue
                move_samples, next_state = sample_centerline(move, state)
                if not grid.can_place(move_samples, arc_len, half, lattice):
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
                if move_count >= TARGET_MOVES:
                    if _try_end(grid, state, arc_len, half, lattice, committed, samples, blocked):
                        complete = True
                        break
                    # Fall through to backtracking when End cannot be placed.
                continue

            if _try_end(grid, state, arc_len, half, lattice, committed, samples, blocked):
                complete = True
                break
            if not committed or backtracks >= BACKTRACKS:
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
) -> bool:
    """Commit a terminal End move when it fits, returning whether it was placed."""
    end = End(1.5)
    signature = move_signature(end, state)
    if signature in blocked:
        return False
    end_samples, _ = sample_centerline(end, state)
    if not grid.can_place(end_samples, arc_len, half, lattice):
        return False
    grid_id = grid.stamp(end_samples, arc_len, half, lattice)
    committed.append(CommittedMove(
        move=end, state=state, samples=tuple(end_samples),
        arc_len=arc_len, grid_id=grid_id, signature=signature,
    ))
    samples.extend(end_samples)
    return True
