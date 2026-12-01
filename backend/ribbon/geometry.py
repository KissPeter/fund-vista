"""Pure ribbon geometry: moves, centre-line sampling and strand offsets.

Every function here is deterministic in its arguments. No clock, randomness,
environment value or hash-randomised iteration feeds the SVG. One unit is
``UNIT_MM`` millimetres; the origin is the top-left corner of the fixed A4
canvas and y grows downwards.

Headings are 45-degree step indices (see ``HEADINGS``), so a walk MAY run
diagonally, but every sampled centre line is either axis aligned or a 45-degree
sweep. ``Twist`` weaves the strand order at full ribbon width and ``Pinch``
narrows the ribbon to the no-touch floor (see ``PINCH_MIN``); both are the
moves the walk only offers when a request asks for crossings (see
``backend.ribbon.walk.candidate_moves``). The ribbon keeps its full width at
both ends: ``End`` terminates the path, it never collapses it.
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
    START_STAGGER_UNITS,
    UNIT_MM,
    WEAVE_SWAP,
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
    """Start of a move: position, heading, width scale and weave order.

    ``swap`` is the strand-order state carried along the walk: 0.0 is the
    plain order, 1.0 the lanes traded by a weave. A ``Twist`` toggles it once
    over its own segment, so the crossing is a SINGLE X rather than the
    double crossing of the old triangular ramp. Every later move inherits the
    state, so the ribbon continues in the exchanged lanes.
    """

    x: float
    y: float
    heading: int
    s: float = 1.0
    swap: float = 0.0


@dataclass(frozen=True)
class PathSample:
    """One centre-line point, its unit tangent, width scale, weave blend and arc length."""

    x: float
    y: float
    dx: float
    dy: float
    s: float
    arc_len: float
    #: Fraction of the strand-ORDER swap at this sample (pen-pixel-shop #1480
    #: D2): 0.0 is the plain order, 1.0 the lanes fully traded (see
    #: ``weave_target``), between is the blend that draws the crossing. Only
    #: ``Twist`` carries a non-zero blend, and it always returns to 0.0 by the
    #: move's end. It is NOT the width scale: the ribbon stays full width
    #: through a weave.
    swap: float = 0.0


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
    """A full-width weave: the strand order swaps over ``length`` and back (#1480 D2)."""

    length: float


@dataclass(frozen=True)
class Pinch:
    """A visible narrowing to ``target`` (clamped to ``PINCH_MIN..PINCH_MAX``),
    never a contact: the floor keeps the strands apart (#1480 D4)."""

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
    """Terminal stub: it closes the path at full width, never collapsed (#1480 D4)."""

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


def _point_for(
    move: Move, state: MoveState, distance: float
) -> tuple[float, float, float, float, float, float]:
    """Point, tangent, width scale and weave blend at ``distance`` along ``move``."""
    if isinstance(move, (Arc, UTurn)):
        radius = move.radius
        total = radius * (math.pi / 2 if isinstance(move, Arc) else math.pi)
        t = min(total, max(0.0, distance)) / radius
        px, py, dx, dy = _curve_local(radius, total, move.turn, t)
        rx, ry = _rotate_local(px, py, state.heading)
        tx, ty = _rotate_local(dx, dy, state.heading)
        return state.x + rx, state.y + ry, tx, ty, state.s, state.swap
    if isinstance(move, Diagonal):
        px, py, dx, dy = _diagonal_local(move, distance)
        rx, ry = _rotate_local(px, py, state.heading)
        tx, ty = _rotate_local(dx, dy, state.heading)
        return state.x + rx, state.y + ry, tx, ty, state.s, state.swap
    dx, dy = HEADINGS[state.heading % 8]
    x, y = state.x + dx * distance, state.y + dy * distance
    fraction = distance / move.length if move.length else 0.0
    swap = 0.0
    if isinstance(move, Twist):
        # The weave (pen-pixel-shop #1480 D2): the ribbon MUST keep its full
        # width (``s`` stays 1.0) while the strand ORDER swaps over its own
        # segment. The ramp is MONOTONIC, from the incoming order to the
        # toggled order, so a twist draws ONE clean X. The old triangular
        # ramp (0 -> 1 -> 0) crossed the same pair twice inside one move and
        # read as a Z-shaped staircase, not a crossing. The order stays
        # toggled afterwards (carried by ``MoveState.swap``), which is the
        # physical behaviour of a twist: the strand colours continue in the
        # exchanged lanes.
        s = 1.0
        swap = state.swap + (1.0 - 2.0 * state.swap) * fraction
    elif isinstance(move, Pinch):
        target = clamp_pinch(move.target)
        if fraction <= 1.0 / 3.0:
            s = 1.0 + (target - 1.0) * fraction * 3.0
        elif fraction <= 2.0 / 3.0:
            s = target
        else:
            s = target + (1.0 - target) * (fraction - 2.0 / 3.0) * 3.0
    else:
        # ``End`` falls through here: it MUST terminate the path at full
        # width, never collapse it (#1480 D4: the collapse to ``s = 0`` is
        # what drew the ladder/rung artifact at the ribbon end).
        s = state.s
    return x, y, dx, dy, s, swap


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
    """State at the end of a committed move.

    ``Twist`` and ``End`` MUST both leave the ribbon at full width: the weave
    toggles the strand order once over its segment (#1480 D2) and the end
    simply terminates the path (#1480 D4). The toggled order is carried in
    the state, so the rest of the ribbon continues in the exchanged lanes.
    """
    length = move_length(move)
    x, y, _dx, _dy, s, swap = _point_for(move, state, length)
    heading = state.heading
    if isinstance(move, Arc):
        heading = (state.heading + move.turn * 2) % 8
    elif isinstance(move, UTurn):
        heading = (state.heading + 4) % 8
    elif isinstance(move, Diagonal):
        heading = state.heading % 8
    elif isinstance(move, Pinch):
        s = 1.0
    return MoveState(round(x, 6), round(y, 6), heading, s, swap)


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
        x, y, dx, dy, s, swap = _point_for(move, state, distance)
        samples.append(PathSample(x, y, dx, dy, s, distance, swap))
    return samples, end_state(move, state)


def strand_offset(k: int, K: int, pitch: float, s: float) -> float:
    """Signed offset of strand ``k`` from the centre line at scale ``s``."""
    return (k - (K - 1) / 2) * pitch * s


def weave_target(k: int, K: int) -> int:
    """The lane index strand ``k`` blends toward inside a weave swap.

    ``WEAVE_SWAP`` selects the permutation (see ``backend.ribbon.config``):
    ``"pair"`` trades neighbouring lanes (the braid, the pinned default:
    each crossing is two strands over a readable length), ``"mirror"``
    reverses the whole order (every pair crosses at once, the rejected
    knot). Both are involutions, so the blend returns the order at swap 0.
    """
    if WEAVE_SWAP == "mirror":
        return K - 1 - k
    if k % 2 == 0:
        return k + 1 if k + 1 < K else k
    return k - 1


def strand_offset_blend(
    k: int, K: int, pitch: float, s: float, swap: float
) -> float:
    """Signed offset of strand ``k`` with a fractional strand-ORDER swap.

    The offset is the linear blend between the plain offset of strand ``k``
    and the plain offset of its weave target (``weave_target(k, K)``, see
    ``WEAVE_SWAP``; pen-pixel-shop #1480 D2). At ``swap == 0.0`` the result
    is exactly ``strand_offset(k, K, pitch, s)`` (the pinned non-crossing
    contract, kept short-circuited so the crossings-off render stays
    byte-identical); at ``1.0`` the lanes are fully traded while the ribbon
    keeps its width.
    """
    plain = strand_offset(k, K, pitch, s)
    if swap == 0.0:
        return plain
    mirror = strand_offset(weave_target(k, K), K, pitch, s)
    if swap >= 1.0:
        return mirror
    return plain + (mirror - plain) * swap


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
    stagger_units: float = START_STAGGER_UNITS,
) -> list[list[str]]:
    """Return ``points`` attributes indexed by strand, then by copy.

    Copy offsets are fixed in millimetres and do not scale with ``s``. They
    never enter the collision radii (which use the centre line only).

    Entry stagger (#1480 owner decision): strand ``k`` begins drawing at
    ``k * stagger_units`` along the centre line, so the six start ends lie at
    different path positions and are spread in BOTH x and y - six separate
    parallel line ends like the ribbon's end, never a comb on one line. The
    stagger only truncates each strand's head: the offset curves (the laid
    ink, the collision band) are untouched, and strands cannot overlap each
    other because their pitch stays ``PITCH_UNITS * s`` with ``s >= PINCH_MIN``
    (the no-touch rule) outside the deliberate weave crossings. A path shorter
    than the demanded stagger keeps a minimum of two points per strand, so a
    strand never degenerates to a dot.
    """
    offset_units = offset_mm / UNIT_MM
    # Global arc position of every sample along the concatenated centre line
    # (chord accumulation: pure, deterministic, sampling step <= 2.0 units).
    positions: list[float] = []
    if samples:
        run = 0.0
        positions.append(0.0)
        for previous, current in zip(samples, samples[1:]):
            run += math.dist((previous.x, previous.y), (current.x, current.y))
            positions.append(run)
    headroom = max(0, len(samples) - 2)
    out: list[list[str]] = []
    for k in range(K):
        need = k * stagger_units
        first = 0
        if need > 0.0:
            while first < headroom and positions[first] < need:
                first += 1
        strand_lines: list[str] = []
        for copy in range(copies):
            shift = (copy - (copies - 1) / 2) * offset_units
            points: list[str] = []
            for sample in samples[first:]:
                nx, ny = -sample.dy, sample.dx
                offset = strand_offset_blend(k, K, pitch, sample.s, sample.swap) + shift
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
