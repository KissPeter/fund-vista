"""Pure ribbon geometry: moves, centre-line sampling and strand offsets.

Every function here is deterministic in its arguments. No clock, randomness,
environment value or hash-randomised iteration feeds the SVG. One unit is
``UNIT_MM`` millimetres; the origin is the top-left corner of the fixed A4
canvas and y grows downwards.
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
HEADINGS: tuple[tuple[float, float], ...] = ((1.0, 0.0), (0.0, 1.0), (-1.0, 0.0), (0.0, -1.0))


@dataclass(frozen=True)
class MoveState:
    """Start of a move: position, axis-aligned heading and width scale."""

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
    radius: float
    turn: int


@dataclass(frozen=True)
class UTurn:
    radius: float
    turn: int


@dataclass(frozen=True)
class Twist:
    length: float


@dataclass(frozen=True)
class Pinch:
    length: float
    target: float


@dataclass(frozen=True)
class End:
    length: float = 1.5


Move = Straight | Arc | UTurn | Twist | Pinch | End

#: Fixed candidate preference. Lower number wins; ties break by this order.
MOVE_ORDER: tuple[str, ...] = ("straight", "arc", "uturn", "twist", "pinch", "end")


def clamp_pinch(requested: float) -> float:
    """Pinch scale is clamped to exactly ``PINCH_MIN..PINCH_MAX``."""
    return min(PINCH_MAX, max(PINCH_MIN, requested))


def lattice_metrics(strands: int) -> tuple[float, float, float]:
    """Return ``(P, H, U)``: pitch, ribbon half width and lattice spacing."""
    pitch = PITCH_MM / UNIT_MM
    half = ((strands - 1) / 2) * pitch
    return pitch, half, 2 * half + pitch


def _rotate_local(px: float, py: float, heading: int) -> tuple[float, float]:
    """Rotate a local (+x heading) point clockwise ``heading`` quarter turns."""
    for _ in range(heading % 4):
        px, py = -py, px
    return px, py


def _curve_local(radius: float, angle: float, turn: int, t: float) -> tuple[float, float, float, float]:
    """Point and tangent relative to the start of a right/left circular move."""
    px = radius * math.sin(t)
    py = turn * radius * (1.0 - math.cos(t))
    dx = math.cos(t)
    dy = turn * math.sin(t)
    _ = angle  # retained in the signature so callers pass the full arc length
    return px, py, dx, dy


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
    dx, dy = HEADINGS[state.heading % 4]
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
    """Arc length of a move (arc/UTurn use their pinned radius)."""
    if isinstance(move, Arc):
        return move.radius * math.pi / 2
    if isinstance(move, UTurn):
        return move.radius * math.pi
    return move.length


def end_state(move: Move, state: MoveState) -> MoveState:
    """State at the end of a committed move."""
    length = move_length(move)
    x, y, _dx, _dy, s = _point_for(move, state, length)
    heading = state.heading
    if isinstance(move, Arc):
        heading = (state.heading + move.turn) % 4
    elif isinstance(move, UTurn):
        heading = (state.heading + 2) % 4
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
