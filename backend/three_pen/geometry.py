"""Deterministic three-pen pattern geometry port.

This is a direct port of the authoritative reference generator. The algorithm,
ordering, formatting and randomness source MUST stay byte-compatible for the
same canonical input.
"""

from __future__ import annotations

import hashlib
import math
import random
from dataclasses import dataclass

from backend.three_pen.config import (
    LAYER_IDS,
    LAYER_SOURCE_NAMES,
    MARK_HALF_MM,
    MARK_OFFSET_MM,
    MARGIN_MM,
    SHEET_H_MM,
    SHEET_W_MM,
    STROKE_MM,
)
from backend.three_pen.schemas import ThreePenDesignRequest


def f(v: float) -> str:
    return f"{v:.2f}"


@dataclass
class Layer:
    name: str
    source_name: str
    d: list[str]
    length: float

    def poly(self, pts: list[tuple[float, float]], closed: bool = False) -> None:
        self.d.append(
            "M" + "L".join(f"{f(x)} {f(y)}" for x, y in pts) + ("Z" if closed else "")
        )
        seq = pts + [pts[0]] if closed else pts
        self.length += sum(math.dist(seq[i], seq[i + 1]) for i in range(len(seq) - 1))

    def circle(self, x: float, y: float, r: float) -> None:
        self.d.append(
            f"M{f(x - r)} {f(y)}a{f(r)} {f(r)} 0 1 0 {f(2 * r)} 0"
            f"a{f(r)} {f(r)} 0 1 0 {f(-2 * r)} 0"
        )
        self.length += 2 * math.pi * r


@dataclass(frozen=True)
class GeometryResult:
    width_mm: float
    height_mm: float
    placed: int
    layers: dict[str, Layer]
    warnings: list[str]


def square_pts(x: float, y: float, s: float, ang: float) -> list[tuple[float, float]]:
    h, c, si = s / 2, math.cos(ang), math.sin(ang)
    return [
        (x + u * c - v * si, y + u * si + v * c)
        for u, v in ((-h, -h), (h, -h), (h, h), (-h, h))
    ]


def generate(body: ThreePenDesignRequest) -> GeometryResult:
    width, height = SHEET_W_MM, SHEET_H_MM
    k = width / 210.0  # 1.0 for A4 portrait, kept for exact port parity
    square = body.square_mm * k
    margin = MARGIN_MM * k
    mark_offset = MARK_OFFSET_MM * k
    nodes_target = max(2, min(200, body.nodes))

    rnd = random.Random(body.seed)

    def rr(a: float, b: float) -> float:
        return a + (b - a) * rnd.random()

    inset = square * 0.71
    x0, x1 = margin + inset, width - margin - inset
    y0, y1 = margin + inset, height - margin - inset

    pts: list[tuple[float, float]] = []
    tries = 0
    md = 0.75 * math.sqrt((x1 - x0) * (y1 - y0) / nodes_target)
    while len(pts) < nodes_target and tries < 20000:
        tries += 1
        if tries % 300 == 0:
            md *= 0.96
        p = (rr(x0, x1), rr(y0, y1))
        if all(math.dist(p, q) >= md for q in pts):
            pts.append(p)
    placed = len(pts)

    edges: list[tuple[int, int]] = []
    in_tree, rest = [0], list(range(1, placed))
    while rest:
        _, i, j = min(
            (math.dist(pts[i], pts[j]), i, j) for i in in_tree for j in rest
        )
        edges.append((i, j))
        in_tree.append(j)
        rest.remove(j)
    have = {frozenset(e) for e in edges}
    added = guard = 0
    while added < body.links and guard < 400 and placed > 2:
        guard += 1
        a = rnd.randrange(placed)
        near = sorted(
            (j for j in range(placed) if j != a),
            key=lambda j: math.dist(pts[a], pts[j]),
        )[:4]
        b = rnd.choice(near)
        edge = frozenset((a, b))
        if edge not in have:
            have.add(edge)
            edges.append((a, b))
            added += 1

    layers = {
        layer_id: Layer(name=layer_id, source_name=source, d=[], length=0.0)
        for layer_id, source in zip(LAYER_IDS, LAYER_SOURCE_NAMES, strict=True)
    }
    bends: list[tuple[float, float]] = []
    mids: list[tuple[float, float]] = []
    for a, b in edges:
        point_a, point_b = pts[a], pts[b]
        if body.right_angle:
            corner = (
                (point_b[0], point_a[1])
                if rnd.random() < 0.5
                else (point_a[0], point_b[1])
            )
            layers["three-pen-blue"].poly([point_a, corner, point_b])
            bends.append(corner)
            mids.append(
                ((point_a[0] + corner[0]) / 2, (point_a[1] + corner[1]) / 2)
            )
        else:
            layers["three-pen-blue"].poly([point_a, point_b])
            bends.append(
                ((point_a[0] + point_b[0]) / 2, (point_a[1] + point_b[1]) / 2)
            )
            mids.append(
                (
                    point_a[0] + (point_b[0] - point_a[0]) * 0.3,
                    point_a[1] + (point_b[1] - point_a[1]) * 0.3,
                )
            )

    for x, y in pts:
        s, ang = rr(square * 0.45, square), rr(-0.45, 0.45)
        layers["three-pen-blue"].poly(square_pts(x, y, s, ang), closed=True)
        if rnd.random() < body.nested_pct / 100:
            layers["three-pen-blue"].poly(
                square_pts(x, y, s * 0.55, ang + rr(-0.3, 0.3)), closed=True
            )
            if rnd.random() < 0.4:
                layers["three-pen-blue"].poly(square_pts(x, y, s * 0.28, ang), closed=True)

    for x, y in bends:
        if rnd.random() < body.circles_pct / 100:
            layers["three-pen-pink"].circle(x, y, rr(3.2, 6.8) * k)

    for x, y in mids:
        if rnd.random() < 0.45:
            r = rr(1.3, 2.6) * k
            layers["three-pen-orange"].circle(x, y, r)
            if rnd.random() < 0.5:
                layers["three-pen-orange"].circle(x, y, r * 0.55)

    if body.marks:
        for cx, cy in (
            (mark_offset, mark_offset),
            (width - mark_offset, height - mark_offset),
        ):
            for layer in layers.values():
                layer.poly([(cx - MARK_HALF_MM, cy), (cx + MARK_HALF_MM, cy)])
                layer.poly([(cx, cy - MARK_HALF_MM), (cx, cy + MARK_HALF_MM)])

    warnings: list[str] = []
    if placed < nodes_target:
        warnings.append("three_pen_nodes_short")
    return GeometryResult(
        width_mm=width,
        height_mm=height,
        placed=placed,
        layers=layers,
        warnings=warnings,
    )


def geometry_source_version() -> str:
    """Short hash of the geometry/render contract inputs."""
    src = "\n".join(
        [
            Path_hash_source(__file__),
            str(SHEET_W_MM),
            str(SHEET_H_MM),
            str(MARGIN_MM),
            str(MARK_OFFSET_MM),
            str(MARK_HALF_MM),
            str(STROKE_MM),
            ",".join(LAYER_IDS),
        ]
    ).encode("utf-8")
    return hashlib.sha256(src).hexdigest()[:12]


def Path_hash_source(path: str) -> str:
    try:
        with open(path, "rb") as fh:
            return hashlib.sha256(fh.read()).hexdigest()
    except OSError:
        return path
