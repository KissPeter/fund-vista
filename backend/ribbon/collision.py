"""Occupancy grid for the three-radius ribbon collision rule.

Cells are two units square. A committed move stamps the centre and both edge
discs of every centre-line sample; an undone move restores exactly the values
its own stamps replaced, which is equivalent to restamping the older journal
entries. Copy offsets never enter these radii.
"""

from __future__ import annotations

import math
from functools import lru_cache
from typing import Sequence

import numpy as np

from backend.ribbon.config import CANVAS_UNITS, R_EDGE_FACTOR, RECENCY_FACTOR, PITCH_UNITS
from backend.ribbon.geometry import PathSample, canvas_fits

CELL_SIZE = 2.0
_GRID_SHAPE = (
    int(math.ceil(CANVAS_UNITS[1] / CELL_SIZE)) + 2,
    int(math.ceil(CANVAS_UNITS[0] / CELL_SIZE)) + 2,
)


def clearance_radii(half_width: float) -> tuple[float, float, float]:
    """Pinned ``(R_BODY, R_EDGE, R_CLEAR)`` for one sample."""
    body = half_width
    edge = R_EDGE_FACTOR * PITCH_UNITS
    return body, edge, body + edge


def collision_discs(
    sample: PathSample, half_width: float
) -> tuple[tuple[float, float, float], ...]:
    """The three discs tested/stamped at one sample: centre, left edge, right edge."""
    body, edge, clear = clearance_radii(half_width)
    nx, ny = -sample.dy, sample.dx
    return (
        (sample.x, sample.y, clear),
        (sample.x + body * nx, sample.y + body * ny, edge),
        (sample.x - body * nx, sample.y - body * ny, edge),
    )


@lru_cache(maxsize=512)
def _disc_offsets(radius_key: float) -> tuple[tuple[int, int], ...]:
    """Cell offsets inside a disc, cached by radius rounded to millunits."""
    radius = radius_key
    reach = int(math.ceil(radius / CELL_SIZE))
    offsets: list[tuple[int, int]] = []
    for dx in range(-reach, reach + 1):
        for dy in range(-reach, reach + 1):
            if (dx * CELL_SIZE) ** 2 + (dy * CELL_SIZE) ** 2 <= radius ** 2 + 1e-9:
                offsets.append((dx, dy))
    return tuple(offsets)


@lru_cache(maxsize=512)
def _disc_offset_array(radius_key: float) -> np.ndarray:
    """Cached numpy offsets matching ``_disc_offsets`` for one radius key."""
    return np.asarray(_disc_offsets(radius_key), dtype=np.int32)


def _cell(x: float, y: float) -> tuple[int, int]:
    return int(math.floor(x / CELL_SIZE)), int(math.floor(y / CELL_SIZE))


class OccupancyGrid:
    """2-unit cell occupancy with an undo journal keyed by move id."""

    def __init__(self) -> None:
        self.cells: dict[tuple[int, int], float] = {}
        self.journal: list[list[tuple[tuple[int, int], float | None]]] = []
        self.ink = np.full(_GRID_SHAPE, np.nan, dtype=np.float64)

    def _iter_disc_cells(self, cx: float, cy: float, radius: float):
        base_x, base_y = _cell(cx, cy)
        for ox, oy in _disc_offsets(round(radius, 3)):
            yield base_x + ox, base_y + oy

    def can_place(
        self,
        samples: Sequence[PathSample],
        arc_len: float,
        half_width: float,
        lattice: float,
        copy_shift: float = 0.0,
    ) -> bool:
        """True when no disc hits older ink and every disc stays on the canvas.

        ``copy_shift`` is the outermost fixed-mm copy offset in user units. It
        widens only the canvas margin: copy offsets never enter a collision
        radius or the occupancy grid. The ``ink`` array mirrors ``cells`` for
        vectorised lookup; the dict stays the undo source of truth.
        """
        grace = RECENCY_FACTOR * lattice
        width, height = CANVAS_UNITS
        ink = self.ink
        for sample in samples:
            current = arc_len + sample.arc_len
            h = half_width * abs(sample.s)
            strand_margin = h + copy_shift
            if not (strand_margin <= sample.x <= width - strand_margin
                    and strand_margin <= sample.y <= height - strand_margin):
                return False
            threshold = current - grace - 1e-9
            for cx, cy, radius in collision_discs(sample, h):
                if not canvas_fits(cx, cy, radius):
                    return False
                base_x, base_y = _cell(cx, cy)
                offsets = _disc_offset_array(round(radius, 3))
                xs = offsets[:, 0] + base_x
                ys = offsets[:, 1] + base_y
                stored = ink[ys, xs]
                if np.any((~np.isnan(stored)) & (stored < threshold)):
                    return False
        return True

    def stamp(
        self,
        samples: Sequence[PathSample],
        arc_len: float,
        half_width: float,
        lattice: float,
    ) -> int:
        """Stamp one move and return its journal id (``lattice`` kept for symmetry)."""
        del lattice
        entry: list[tuple[tuple[int, int], float | None]] = []
        touched: set[tuple[int, int]] = set()
        ink = self.ink
        for sample in samples:
            current = arc_len + sample.arc_len
            h = half_width * abs(sample.s)
            for cx, cy, radius in collision_discs(sample, h):
                for key in self._iter_disc_cells(cx, cy, radius):
                    old = self.cells.get(key)
                    if old is not None and old >= current:
                        continue
                    if key not in touched:
                        touched.add(key)
                        entry.append((key, old))
                    self.cells[key] = current
                    ink[key[1], key[0]] = current
        self.journal.append(entry)
        return len(self.journal) - 1

    def undo(self, move_id: int) -> None:
        """Clear one move's cells and restore the values left by earlier moves."""
        if move_id != len(self.journal) - 1:
            raise ValueError(f"move {move_id} is not the last committed move")
        entry = self.journal.pop()
        ink = self.ink
        for key, old in reversed(entry):
            if old is None:
                self.cells.pop(key, None)
                ink[key[1], key[0]] = np.nan
            else:
                self.cells[key] = old
                ink[key[1], key[0]] = old
