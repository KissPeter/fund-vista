"""Pure ribbon geometry: moves, centre-line sampling and strand offsets.

Every function here is deterministic in its arguments. No clock, randomness,
environment value or hash-randomised iteration feeds the SVG. One unit is
``UNIT_MM`` millimetres; the origin is the top-left corner of the fixed A4
canvas and y grows downwards.

Headings are 45-degree step indices (see ``HEADINGS``), so a walk MAY run
diagonally, but every sampled centre line is either axis aligned or a 45-degree
sweep. ``Twist`` and ``Pinch`` narrow the ribbon to (or near) a point, the
moves the owner groups under "crossings": the walk only offers them when a
request asks for crossings (see ``backend.ribbon.walk.candidate_moves``).
"""

from __future__ import annotations

import hashlib
import math
import os
from dataclasses import dataclass
from typing import Sequence

from backend.ribbon.config import (
    CANVAS_UNITS,
    PINCH_MAX,
    PINCH_MIN,
    PITCH_MM,
    UNIT_MM,
)

P = PITCH_MM / UNIT_MM

#: cos/sin of 45 degrees, the only non-axis value the heading frame uses.
_SQ2 = math.sqrt(2.0) / 2.0

#: Unit tangent of every heading, as 45-degree step indices. Index ``h`` points
#: at ``h * 45`` degrees (y grows downwards), so ``0`` is right, ``2`` down,
#: ``4`` left and ``6`` up. The four axis headings keep the values the walk
#: used before diagonal sweeps existed; ``1, 3, 5, 7`` are the diagonals.
HEADINGS: tuple[tuple[float, float], ...] = (
    (1.0, 0.0), (_SQ2, _SQ2), (0.0, 1.0), (-_SQ2, _SQ2),
    (-1.0, 0.0), (-_SQ2, -_SQ2), (0.0, -1.0), (_SQ2, -_SQ2),
)

#: Turn angle of one diagonal bend, in radians (a 45 degree sweep).
DIAGONAL_BEND = math.pi / 4.0


@dataclass(frozen=True)
class MoveState:
    """Start of a move: position, 45-degree step heading and width scale."""

    x: float
    y: float
    heading: int
    s: float = 1.0


@dataclass(frozen=True)
class PathSample:
    """One centre-line point, its unit tangent, width scale and arc length."""

    x: float
    y: float
    dx: float
    dy: float
    s: float
    arc_len: float


@dataclass(frozen=True)
class Straight:
    length: float


@dataclass(frozen=True)
class Arc:
    """A 90 degree turn. ``wide`` marks the larger radius variant (F-011)."""

    radius: float
    turn: int
    wide: bool = False


@dataclass(frozen=True)
class UTurn:
    """A 180 degree turn. ``wide`` marks the larger radius variant (F-011)."""

    radius: float
    turn: int
    wide: bool = False


@dataclass(frozen=True)
class Twist:
    length: float


@dataclass(frozen=True)
class Pinch:
    length: float
    target: float


@dataclass(frozen=True)
class Diagonal:
    """An S-curve into a 45 degree run and back out again.

    The ribbon leaves along a diagonal and returns to its entry heading, so the
    finished move is axis aligned again. ``turn`` picks the side, ``lanes`` the
    net lateral shift in lane units, ``radius`` the bend radius and ``run`` the
    length of the 45 degree middle segment (derived, see :func:`diagonal_run`).
    """

    radius: float
    lanes: int
    turn: int
    run: float


@dataclass(frozen=True)
class End:
    length: float = 1.5


Move = Straight | Arc | UTurn | Twist | Pinch | Diagonal | End

#: The complete candidate vocabulary. Every name ``candidate_moves`` may emit
#: MUST appear here; the tuple is the whitelist, ``WEIGHTS`` the preference.
#: ``sweep`` and ``sweep_lead`` are the same diagonal move at two ranks: the
#: sampled lead lets a lane change compete with the tight arc.
MOVE_ORDER: tuple[str, ...] = (
    "arc", "arc_wide", "uturn", "uturn_wide", "sweep", "sweep_lead",
    "straight", "twist", "pinch", "end",
)


def clamp_pinch(requested: float) -> float:
    """Pinch scale is clamped to exactly ``PINCH_MIN..PINCH_MAX``."""
    return min(PINCH_MAX, max(PINCH_MIN, requested))


def lattice_metrics(strands: int) -> tuple[float, float, float]:
    """Return ``(P, H, U)``: pitch, ribbon half width and lattice spacing."""
    pitch = PITCH_MM / UNIT_MM
    half = ((strands - 1) / 2) * pitch
    return pitch, half, 2 * half + pitch


def _rotate_local(px: float, py: float, heading: int) -> tuple[float, float]:
    """Rotate a local (+x heading) point by ``heading`` 45-degree steps.

    Axis steps (even indices) stay exact integer swaps, as before the diagonal
    move; the odd steps use ``sqrt(2)/2`` exactly once.
    """
    cos, sin = HEADINGS[heading % 8]
    if cos == 0.0:
        return -py * sin, px * sin
    if sin == 0.0:
        return px * cos, py * cos
    return px * cos - py * sin, px * sin + py * cos


def _curve_local(radius: float, angle: float, turn: int, t: float) -> tuple[float, float, float, float]:
    """Point and tangent relative to the start of a right/left circular move."""
    px = radius * math.sin(t)
    py = turn * radius * (1.0 - math.cos(t))
    dx = math.cos(t)
    dy = turn * math.sin(t)
    _ = angle  # retained in the signature so callers pass the full arc length
    return px, py, dx, dy


def diagonal_run(radius: float, lanes: int, lane_unit: float) -> float:
    """Length of the 45 degree run that shifts a sweep by exactly ``lanes`` lanes.

    One 45 degree bend of ``radius`` advances the centre line by
    ``radius * sin(45)`` along the entry heading and pushes it
    ``radius * (1 - cos(45))`` sideways; the return bend adds the same. The
    diagonal run therefore carries the rest of the demanded shift, which is
    ``lanes * lane_unit``.
    """
    if radius <= 0.0 or lanes < 1 or lane_unit <= 0.0:
        raise ValueError("a diagonal sweep needs a positive radius and lane unit")
    bend_lateral = 2.0 * radius * (1.0 - _SQ2)
    run = (lanes * lane_unit - bend_lateral) / _SQ2
    if run <= 0.0:
        raise ValueError("diagonal bend is wider than the demanded lane shift")
    return run


def diagonal(lane_unit: float, lanes: int, turn: int) -> Diagonal:
    """Build the S-curve that shifts the ribbon by ``lanes`` lanes to ``turn``."""
    if turn not in (-1, 1):
        raise ValueError("diagonal turn must be -1 or 1")
    radius = lane_unit
    run = round(diagonal_run(radius, lanes, lane_unit), 6)
    return Diagonal(radius=round(radius, 6), lanes=lanes, turn=turn, run=run)


def diagonal_displacement(move: Diagonal) -> tuple[float, float]:
    """Net ``(forward, lateral)`` shift of a completed sweep, in its own frame.

    ``lateral`` carries the ``turn`` sign: positive is the side the sweep bends
    toward. The lateral shift is ``lanes`` lane units by construction (see
    :func:`diagonal_run`); the forward advance is the two bend chords plus the
    projection of the diagonal run.
    """
    forward = 2.0 * move.radius * _SQ2 + move.run * _SQ2
    lateral = move.turn * (2.0 * move.radius * (1.0 - _SQ2) + move.run * _SQ2)
    return forward, lateral


def _diagonal_local(move: Diagonal, distance: float) -> tuple[float, float, float, float]:
    """Point and tangent of a sweep at ``distance``, in the move's own frame.

    Local ``+x`` is the entry heading and local ``+y`` is the side ``turn``
    sweeps toward. The move is three pieces: a 45 degree bend out, a straight
    diagonal run, a 45 degree bend back to the entry heading.
    """
    radius, turn, run = move.radius, move.turn, move.run
    bend = radius * DIAGONAL_BEND
    if distance <= bend:
        t = max(0.0, distance) / radius
        return (radius * math.sin(t), turn * radius * (1.0 - math.cos(t)),
                math.cos(t), turn * math.sin(t))
    if distance <= bend + run:
        along = distance - bend
        return ((radius + along) * _SQ2,
                turn * (radius * (1.0 - _SQ2) + along * _SQ2),
                _SQ2, turn * _SQ2)
    tau = min(DIAGONAL_BEND, max(0.0, distance - bend - run) / radius)
    origin_x = (radius + run) * _SQ2
    origin_y = turn * (radius * (1.0 - _SQ2) + run * _SQ2)
    px, py = radius * math.sin(tau), -turn * radius * (1.0 - math.cos(tau))
    rx, ry = _rotate_local(px, py, turn)
    tx, ty = _rotate_local(math.cos(tau), -turn * math.sin(tau), turn)
    return origin_x + rx, origin_y + ry, tx, ty


def _point_for(move: Move, state: MoveState, distance: float) -> tuple[float, float, float, float, float]:
    """Point, tangent and scale at ``distance`` along ``move`` from ``state``."""
    if isinstance(move, (Arc, UTurn)):
        radius = move.radius
        total = radius * (math.pi / 2 if isinstance(move, Arc) else math.pi)
        t = min(total, max(0.0, distance)) / radius
        px, py, dx, dy = _curve_local(radius, total, move.turn, t)
        rx, ry = _rotate_local(px, py, state.heading)
        tx, ty = _rotate_local(dx, dy, state.heading)
        return state.x + rx, state.y + ry, tx, ty, state.s
    if isinstance(move, Diagonal):
        px, py, dx, dy = _diagonal_local(move, distance)
        rx, ry = _rotate_local(px, py, state.heading)
        tx, ty = _rotate_local(dx, dy, state.heading)
        return state.x + rx, state.y + ry, tx, ty, state.s
    dx, dy = HEADINGS[state.heading % 8]
    x, y = state.x + dx * distance, state.y + dy * distance
    fraction = distance / move.length if move.length else 0.0
    if isinstance(move, Twist):
        s = 1.0 - 2.0 * fraction
    elif isinstance(move, Pinch):
        target = clamp_pinch(move.target)
        if fraction <= 1.0 / 3.0:
            s = 1.0 + (target - 1.0) * fraction * 3.0
        elif fraction <= 2.0 / 3.0:
            s = target
        else:
            s = target + (1.0 - target) * (fraction - 2.0 / 3.0) * 3.0
    elif isinstance(move, End):
        s = 1.0 - fraction
    else:
        s = state.s
    return x, y, dx, dy, s


def move_length(move: Move) -> float:
    """Arc length of a move (arc/UTurn/sweep use their pinned radius)."""
    if isinstance(move, Arc):
        return move.radius * math.pi / 2
    if isinstance(move, UTurn):
        return move.radius * math.pi
    if isinstance(move, Diagonal):
        return 2.0 * move.radius * DIAGONAL_BEND + move.run
    return move.length


def end_state(move: Move, state: MoveState) -> MoveState:
    """State at the end of a committed move."""
    length = move_length(move)
    x, y, _dx, _dy, s = _point_for(move, state, length)
    heading = state.heading
    if isinstance(move, Arc):
        heading = (state.heading + move.turn * 2) % 8
    elif isinstance(move, UTurn):
        heading = (state.heading + 4) % 8
    elif isinstance(move, Diagonal):
        heading = state.heading % 8
    elif isinstance(move, Twist):
        s = -1.0
    elif isinstance(move, Pinch):
        s = 1.0
    elif isinstance(move, End):
        s = 0.0
    return MoveState(round(x, 6), round(y, 6), heading, s)


def sample_centerline(
    move: Move, state: MoveState, step: float = 2.0
) -> tuple[list[PathSample], MoveState]:
    """Sample a move at most ``step`` units apart, including both endpoints."""
    if step <= 0:
        raise ValueError("sample step must be positive")
    length = move_length(move)
    count = max(1, math.ceil(length / step))
    samples: list[PathSample] = []
    for index in range(count + 1):
        distance = length * index / count
        x, y, dx, dy, s = _point_for(move, state, distance)
        samples.append(PathSample(x, y, dx, dy, s, distance))
    return samples, end_state(move, state)


def strand_offset(k: int, K: int, pitch: float, s: float) -> float:
    """Signed offset of strand ``k`` from the centre line at scale ``s``."""
    return (k - (K - 1) / 2) * pitch * s


def max_copy_shift(copies: int, offset_mm: float) -> float:
    """Outermost fixed-mm copy offset, in SVG user units.

    Copy ``j`` sits at ``(j - (copies - 1) / 2) * offset_mm / UNIT_MM`` along
    the normal. The absolute value of the last copy is the extra canvas margin
    the walk must reserve; it never enters a collision radius.
    """
    if copies < 1:
        raise ValueError("copies must be at least 1")
    return (copies - 1) / 2 * offset_mm / UNIT_MM


def strand_polylines(
    samples: Sequence[PathSample], K: int, pitch: float,
    copies: int, offset_mm: float,
) -> list[list[str]]:
    """Return ``points`` attributes indexed by strand, then by copy.

    Copy offsets are fixed in millimetres and do not scale with ``s``. They
    never enter the collision radii (which use the centre line only).
    """
    offset_units = offset_mm / UNIT_MM
    out: list[list[str]] = []
    for k in range(K):
        strand_lines: list[str] = []
        for copy in range(copies):
            shift = (copy - (copies - 1) / 2) * offset_units
            points: list[str] = []
            for sample in samples:
                nx, ny = -sample.dy, sample.dx
                offset = strand_offset(k, K, pitch, sample.s) + shift
                points.append(f"{sample.x + nx * offset:.3f},{sample.y + ny * offset:.3f}")
            strand_lines.append(" ".join(points))
        out.append(strand_lines)
    return out


def geometry_source_version() -> str:
    """Content hash of the pinned algorithm modules, used in the cache key."""
    here = os.path.dirname(os.path.abspath(__file__))
    names = ("config.py", "palette.py", "geometry.py", "collision.py", "walk.py", "render.py")
    digest = hashlib.sha256()
    for name in names:
        digest.update(name.encode("ascii"))
        with open(os.path.join(here, name), "rb") as fh:
            digest.update(fh.read())
    return digest.hexdigest()[:12]


def canvas_fits(x: float, y: float, radius: float) -> bool:
    """True when a disc of ``radius`` at ``(x, y)`` stays inside the canvas."""
    width, height = CANVAS_UNITS
    return radius <= x <= width - radius and radius <= y <= height - radius
