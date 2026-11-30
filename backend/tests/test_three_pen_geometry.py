"""Three-pen pure geometry contract (no app import and no network client)."""

from __future__ import annotations

import hashlib
import json
import math
import random
import re
from unittest import mock

from backend.three_pen import geometry
from backend.three_pen.config import LAYER_IDS as CONFIG_LAYER_IDS
from backend.three_pen.config import MARGIN_MM, SHEET_H_MM, SHEET_W_MM
from backend.three_pen.render import geometry_source_version
from backend.three_pen.schemas import ThreePenDesignRequest

BOOT_BODY = {
    "seed": 417,
    "paper": "white",
    "pen": "blue",
    "nodes": 24,
    "square_mm": 18,
    "links": 6,
    "circles_pct": 60,
    "nested_pct": 40,
    "right_angle": True,
    "marks": True,
}

GOLDEN_PATH_SHA = {
    "three-pen-blue": "74df5effa04a6bf76d367577b843daf52d4af26f722653f6498dbc704ce915b1",
    "three-pen-pink": "8a49e5edd67f681b23d340a610a978d1f8849aa1d7881ff72a792518f041b1c8",
    "three-pen-orange": "fdc539e2b27139dfdfffc9eef86bccda0fe5847c3200418e1220c295e1c8edd2",
}
LAYER_IDS = tuple(GOLDEN_PATH_SHA)
EDGE_COUNT = 29  # 23 Prim edges plus the six extra links of the boot body.


def boot_layers(**overrides):
    return geometry.generate(_body(**overrides))


def _body(**overrides):
    merged = {**BOOT_BODY, **overrides}
    if merged["marks"] is True:
        return ThreePenDesignRequest(**merged)
    # The wire forbids marks=false; geometry still supports the recorded variant.
    return ThreePenDesignRequest.model_construct(**merged)


def _path(layer):
    return "".join(layer.d)


def _sha(layer):
    return hashlib.sha256(_path(layer).encode("utf-8")).hexdigest()


def _m_count(layer):
    return _path(layer).count("M")


def _body_design_key(body: ThreePenDesignRequest) -> str:
    from backend.three_pen.router import _design_key

    return _design_key(body)


def test_seed_417_places_24_nodes_and_matches_reference_lengths():
    result = boot_layers()
    assert result.placed == 24
    assert tuple(round(result.layers[name].length / 1000, 2) for name in LAYER_IDS) == (3.13, 0.52, 0.14)
    assert {name: _sha(result.layers[name]) for name in LAYER_IDS} == GOLDEN_PATH_SHA


def test_geometry_replay_is_byte_identical():
    from backend.three_pen.render import render_svgs

    first, second = boot_layers(), boot_layers()
    assert {name: _path(first.layers[name]) for name in LAYER_IDS} == {
        name: _path(second.layers[name]) for name in LAYER_IDS
    }
    _, _, preview_a, plot_a = render_svgs(_body())
    _, _, preview_b, plot_b = render_svgs(_body())
    assert preview_a.encode("utf-8") == preview_b.encode("utf-8")
    assert plot_a.encode("utf-8") == plot_b.encode("utf-8")
    for svg in (preview_a, plot_a):
        assert not re.search(r"20\d\d-\d\d-\d\dT\d\d:\d\d:\d\d", svg)
        assert not re.search(
            r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", svg
        )


def test_seed_change_changes_path_data_and_design_key():
    boot, changed = boot_layers(), boot_layers(seed=418)
    assert all(_path(boot.layers[name]) != _path(changed.layers[name]) for name in LAYER_IDS)
    assert re.fullmatch(r"[0-9a-f]{12}", geometry_source_version())
    boot_key = _body_design_key(_body())
    changed_key = _body_design_key(_body(seed=418))
    assert re.fullmatch(r"[0-9a-f]{64}", boot_key)
    assert boot_key != changed_key


def test_geometry_source_version_is_stable_hex():
    version = geometry_source_version()
    assert re.fullmatch(r"[0-9a-f]{12}", version)
    assert version == geometry_source_version()


def test_node_placement_md_decay_cap_and_short_warning(monkeypatch):
    """Force 11 accepted points, then 19 989 rejections up to the hard cap."""
    inset = BOOT_BODY["square_mm"] * 0.71
    x0, x1 = MARGIN_MM + inset, SHEET_W_MM - MARGIN_MM - inset
    y0, y1 = MARGIN_MM + inset, SHEET_H_MM - MARGIN_MM - inset
    grid = [(((i % 4) + 0.5) / 4, ((i // 4) + 0.5) / 3) for i in range(11)]

    class _PlacementRandom(random.Random):
        def __init__(self, seed):
            super().__init__(seed)
            self.placement_pairs = 0
            self._pending_y = False

        def _axes(self):
            if self.placement_pairs < len(grid):
                return grid[self.placement_pairs]
            return grid[0]

        def random(self):
            if self.placement_pairs >= 20000:
                # Later geometry uses the same Random for randrange(); its
                # rejection sampler needs ordinary [0, 1) values.
                return super().random()
            u, v = self._axes()
            value = v if self._pending_y else u
            if self._pending_y:
                self.placement_pairs += 1
            self._pending_y = not self._pending_y
            return x0 + (x1 - x0) * value if not self._pending_y else y0 + (y1 - y0) * value

    fake = _PlacementRandom(BOOT_BODY["seed"])
    monkeypatch.setattr(geometry.random, "Random", lambda seed: fake)
    real_dist = geometry.math.dist
    comparisons = 0

    def counted_dist(a, b):
        nonlocal comparisons
        comparisons += 1
        # The first 11 accepted points need 0+1+...+10 comparisons.
        return real_dist(a, b) if comparisons <= 55 else 0.0

    monkeypatch.setattr(geometry.math, "dist", counted_dist)
    result = boot_layers()

    assert result.placed == 11
    assert result.warnings == ["three_pen_nodes_short"]
    assert fake.placement_pairs == 20000
    assert fake._pending_y is False


def test_node_placement_md_decays_at_300_and_600_tries(monkeypatch):
    """Accept a point only when the shrinking minimum distance lets it in."""
    inset = BOOT_BODY["square_mm"] * 0.71
    x0, x1 = MARGIN_MM + inset, SHEET_W_MM - MARGIN_MM - inset
    y0, y1 = MARGIN_MM + inset, SHEET_H_MM - MARGIN_MM - inset
    md0 = 0.75 * math.sqrt((x1 - x0) * (y1 - y0) / BOOT_BODY["nodes"])
    first_gap, second_gap = 29.0, 27.8
    assert md0 * 0.96 ** 2 < second_gap < md0 * 0.96 < first_gap < md0
    script = (
        [(0.0, 0.0)] * 300
        + [(first_gap / (x1 - x0), 0.0)] * 300
        + [((first_gap + second_gap) / (x1 - x0), 0.0)]
    )

    class _ScriptedRandom(random.Random):
        def __init__(self, seed):
            super().__init__(seed)
            self.values = list(script)
            self.pairs = 0
            self._pending_y = False

        def random(self):
            if not self.values:
                return super().random()
            u, v = self.values[0]
            value = v if self._pending_y else u
            if self._pending_y:
                self.values.pop(0)
                self.pairs += 1
            self._pending_y = not self._pending_y
            return value

    fake = _ScriptedRandom(BOOT_BODY["seed"])
    monkeypatch.setattr(geometry.random, "Random", lambda seed: fake)
    body = _body().model_copy(update={"nodes": 2, "links": 0})
    result = geometry.generate(body)

    assert result.placed == 2
    assert fake.pairs == 601
    assert fake.values == []


def test_extra_links_use_four_nearest_neighbours():
    choices, sources = [], []
    real_choice, real_randrange = random.Random.choice, random.Random.randrange

    def spy_choice(self, seq):
        near = list(seq)
        chosen = real_choice(self, seq)
        choices.append((near, chosen))
        return chosen

    def spy_randrange(self, stop, *args):
        value = real_randrange(self, stop, *args)
        sources.append(value)
        return value

    with mock.patch.object(random.Random, "choice", spy_choice), mock.patch.object(
        random.Random, "randrange", spy_randrange
    ):
        result = boot_layers()

    assert result.placed == 24
    assert len(sources) == len(choices)
    assert BOOT_BODY["links"] <= len(choices) <= 400
    assert all(len(near) == 4 and chosen in near for near, chosen in choices)


def test_duplicate_link_choices_hit_the_400_try_guard():
    """Always picking the same far neighbour leaves one extra edge, then guard."""
    choices: list[list[int]] = []
    ranges = 0
    real_poly = geometry.Layer.poly
    edge_points: list[list[tuple[float, float]]] = []
    collecting = True

    def spy_choice(self, seq):
        near = list(seq)
        choices.append(near)
        return near[-1]

    def spy_randrange(self, stop, *args):
        nonlocal ranges
        ranges += 1
        return 0

    def spy_poly(self, pts, closed=False):
        nonlocal collecting
        real_poly(self, pts, closed)
        if not collecting:
            return
        if closed:
            collecting = False
        else:
            edge_points.append(list(pts))

    with mock.patch.object(random.Random, "choice", spy_choice), mock.patch.object(
        random.Random, "randrange", spy_randrange
    ), mock.patch.object(geometry.Layer, "poly", spy_poly):
        result = boot_layers(links=12)

    assert result.placed == 24
    assert len(choices) == ranges == 400
    # One tree edge per node pair plus the single non-duplicate extra link.
    assert len(edge_points) == result.placed


def test_squares_circles_and_crosses_match_reference():
    marked, plain = boot_layers(), boot_layers(marks=False)
    assert tuple(_m_count(marked.layers[name]) for name in LAYER_IDS) == (74, 21, 16)
    assert tuple(_m_count(plain.layers[name]) for name in LAYER_IDS) == (70, 17, 12)
    crosses = (
        "M7.00 10.00L13.00 10.00",
        "M10.00 7.00L10.00 13.00",
        "M197.00 287.00L203.00 287.00",
        "M200.00 284.00L200.00 290.00",
    )
    for name in LAYER_IDS:
        assert _path(marked.layers[name]).endswith("".join(crosses))
        assert crosses[0] not in _path(plain.layers[name])


def test_right_angle_and_straight_variants_use_one_random_call_per_edge():
    calls = 0
    real_random = random.Random.random

    def counting(self):
        nonlocal calls
        calls += 1
        return real_random(self)

    real_poly = geometry.Layer.poly

    def instrument(right_angle: bool):
        nonlocal calls
        edges = []
        in_edges = True
        last = 0

        def spy_poly(self, pts, closed=False):
            nonlocal calls, in_edges, last
            real_poly(self, pts, closed)
            if closed:
                in_edges = False
                return
            if not in_edges:
                return  # registration crosses follow the square phase
            if not edges:
                last = calls
                edges.append((None, list(pts)))
            else:
                edges.append((calls - last, list(pts)))
                last = calls

        calls = 0
        with mock.patch.object(random.Random, "random", counting), mock.patch.object(
            geometry.Layer, "poly", spy_poly
        ):
            result = boot_layers(right_angle=right_angle)
        assert len(edges) == EDGE_COUNT
        return result, edges

    bent, bent_edges = instrument(True)
    straight, straight_edges = instrument(False)
    assert all(delta == 1 for delta, _ in bent_edges[1:])
    assert all(delta == 0 for delta, _ in straight_edges[1:])
    for _, pts in bent_edges:
        a, corner, b = pts
        assert corner in ((b[0], a[1]), (a[0], b[1]))
    for _, pts in straight_edges:
        assert len(pts) == 2
    assert bent.layers["three-pen-blue"].length > straight.layers["three-pen-blue"].length


def test_plot_variant_changes_strokes_only():
    from backend.three_pen.render import render_svgs

    _, _, preview, plot = render_svgs(_body())
    preview_groups = re.findall(r"<g id=.*?</g>", preview, re.DOTALL)
    plot_groups = re.findall(r"<g id=.*?</g>", plot, re.DOTALL)
    assert len(preview_groups) == len(plot_groups) == 3
    for preview_group, plot_group in zip(preview_groups, plot_groups, strict=True):
        black = re.sub(r'stroke="#[0-9a-f]{6}"', 'stroke="#000000"', preview_group)
        assert black == plot_group
    assert CONFIG_LAYER_IDS == LAYER_IDS


def test_all_coordinates_have_two_decimals():
    result = boot_layers()
    for name in LAYER_IDS:
        numbers = re.findall(r"-?\d+(?:\.\d+)?", _path(result.layers[name]))
        assert numbers
        # SVG arc flags are integers by grammar; all emitted coordinates use f"{v:.2f}".
        assert {value for value in numbers if "." not in value} <= {"0", "1"}
        assert all(re.fullmatch(r"-?\d+\.\d{2}", value) for value in numbers if "." in value)
    from backend.three_pen.render import render_svgs

    _, _, preview, _ = render_svgs(_body())
    for group in re.findall(r"<g id=.*?</g>", preview, re.DOTALL):
        assert 'fill="none"' in group
        assert 'stroke-linecap="round"' in group
        assert 'stroke-linejoin="round"' in group
        assert 'stroke-width="0.40"' in group
