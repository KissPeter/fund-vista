"""Weather artwork composition: layers, text-free output, determinism, budgets, labels."""

from __future__ import annotations

import datetime as dt
import re

import pytest

from backend.weather import config as C
from backend.weather.extrema import find_extrema
from backend.weather.fields import field_cache_key
from backend.weather.lettering import Box, choose_slot, lettering
from backend.weather.render import compose_artwork, fit_frame
from backend.weather.schemas import BBox, RenderRequest
from backend.weather.service import RenderSpec
from backend.weather.streamlines import streamlines

from backend.tests.weather_render_fixtures import fixture_fields, fixture_geo

OPTIONAL = ("isobars", "z500", "isotherms", "markers")


@pytest.fixture(scope="module")
def inputs():
    fields = fixture_fields()
    from backend.tests.weather_render_fixtures import fixture_subset

    sub = fixture_subset()
    return fields, (sub.lat, sub.lon), fixture_geo()


def _compose(inputs, layers, cities=("Budapest",), orientation="landscape"):
    fields, grid, geo = inputs
    needed = {k: v for k, v in fields.items()}
    return compose_artwork(region=C.EUROPE, orientation=orientation, layers=tuple(layers),
                           cities=tuple(cities), geo=geo, grid=grid, fields=needed)


def _groups(svg: str) -> set[str]:
    return set(re.findall(r'data-layer="([a-z0-9]+)"', svg))


def test_default_layers_only(inputs):
    art = _compose(inputs, C.DEFAULT_LAYERS)
    assert _groups(art.svg) == {"coast", "borders", "streamlines", "cities"}


@pytest.mark.parametrize("layer", OPTIONAL)
def test_optional_layer_appears_only_when_asked(inputs, layer):
    assert layer not in _groups(_compose(inputs, C.DEFAULT_LAYERS).svg)
    art = _compose(inputs, (*C.DEFAULT_LAYERS, layer))
    assert _groups(art.svg) == {"coast", "borders", "streamlines", "cities", layer}


def test_no_text_or_image_in_output(inputs):
    art = _compose(inputs, C.LAYER_IDS, cities=tuple(C.CITIES))
    assert "<text" not in art.svg
    assert "<image" not in art.svg
    assert art.svg.startswith("<svg")


def test_deterministic_for_equal_input(inputs):
    a = _compose(inputs, C.LAYER_IDS, cities=tuple(C.CITIES))
    b = _compose(inputs, C.LAYER_IDS, cities=tuple(C.CITIES))
    assert a.svg == b.svg
    assert a.stats == b.stats


def test_stats_minutes_follow_the_pen_speed(inputs):
    art = _compose(inputs, C.LAYER_IDS, cities=tuple(C.CITIES))
    total = art.stats["total"]
    assert total["minutes"] == pytest.approx(total["mm"] / C.PLOT_SPEED_MM_S / 60.0, abs=0.01)
    summed = sum(v["mm"] for v in art.stats["layers"].values())
    assert total["mm"] == pytest.approx(summed, abs=0.5)


def test_streamline_budget_respected(inputs):
    fields, (lat, lon), _geo = inputs
    res = streamlines(fields["u250"], fields["v250"], lat, lon,
                      frame=fit_frame(C.EUROPE, "landscape"))
    assert len(res.lines) <= C.STREAM_MAX_PATHS
    assert sum(line.length_mm for line in res.lines) <= C.STREAM_PAPER_BUDGET_MM


def test_city_label_slots_do_not_overlap():
    frame = fit_frame(C.EUROPE, "landscape")
    taken: list[Box] = []
    slots: list[Box] = []
    for name, (lat, lon) in C.CITIES.items():
        x, y = frame.xy_point(lon, lat)
        r = C.CITY_DOT_MM
        anchor = (x - r, y - r, x + r, y + r)
        dot = Box(*anchor)
        if not dot.inside(frame.box):
            continue
        taken.append(dot)
        slot = choose_slot(lettering(name, C.LABEL_HEIGHT_MM), anchor, taken, frame.box, gap=0.8)
        if slot is not None:
            taken.append(slot)
            slots.append(slot)
    assert len(slots) >= len(C.CITIES) - 2
    for i, a in enumerate(slots):
        for b in slots[i + 1:]:
            assert not a.overlaps(b), (a, b)


def test_markers_are_separated_and_not_duplicated(inputs):
    fields, (lat, lon), _geo = inputs
    marks = find_extrema(fields["mslp_hpa"], lon, lat)
    for i, a in enumerate(marks):
        for b in marks[i + 1:]:
            if a.kind == b.kind:
                from backend.weather.geo import km_between

                assert km_between(a.lon, a.lat, b.lon, b.lat) >= C.MIN_EXTREMA_SEPARATION_KM


def test_attribution_names_creator_modification_licence_and_year():
    text = C.attribution(2031)
    assert "Copernicus Climate Change Service" in text
    assert "ECMWF" in text
    assert "modified" in text
    assert "CC BY 4.0" in text
    assert "2031" in text
    assert str(dt.datetime.now(dt.timezone.utc).year) in C.attribution()


@pytest.mark.parametrize("orientation", ["landscape", "portrait"])
def test_artwork_carries_no_credit_line(inputs, orientation):
    fields, grid, geo = inputs
    art = compose_artwork(region=C.EUROPE, orientation=orientation, layers=C.LAYER_IDS,
                          cities=tuple(C.CITIES), geo=geo, grid=grid, fields=fields)
    assert "sourceline" not in _groups(art.svg)
    assert "sourceline" not in art.stats["layers"]
    assert "<text" not in art.svg


def test_legacy_sourceline_group_still_rides_the_pen_ink():
    from backend.fulfillment.ink_split import weather_group_ink

    assert weather_group_ink("sourceline", "black", {"sourceline": "red", "streamlines": "red"}) == "black"


def test_frame_stays_on_the_sheet_for_both_orientations():
    for orientation, (w, h) in C.SHEET_MM.items():
        frame = fit_frame(C.EUROPE, orientation)
        b = frame.box
        assert b.x0 >= C.ARTWORK_INSET_MM - 1e-6 and b.x1 <= w - C.ARTWORK_INSET_MM + 1e-6
        assert b.y0 >= C.ARTWORK_INSET_MM - 1e-6 and b.y1 <= h - C.ARTWORK_INSET_MM + 1e-6


def test_closed_ring_keeps_its_shape():
    import numpy as np

    from backend.weather.geo import simplify

    theta = np.linspace(0, 2 * np.pi, 80, endpoint=True)
    ring = [(float(10 + 2 * np.cos(t)), float(50 + 2 * np.sin(t))) for t in theta]
    out = simplify(ring, 0.05)
    assert len(out) > 8
    assert out[0] == out[-1]
    assert len(out) < len(ring)


def test_bbox_accepts_an_ordered_box_inside_the_span_limits():
    BBox(south=45.0, west=10.0, north=55.0, east=30.0)
    BBox(south=-90.0, west=-180.0, north=-89.0, east=-179.0)  # snaps to a 1 deg south-polar box


@pytest.mark.parametrize("box", [
    {"south": 55.0, "west": 10.0, "north": 45.0, "east": 30.0},  # inverted lat
    {"south": 45.0, "west": 30.0, "north": 55.0, "east": 10.0},  # inverted lon
    {"south": 45.0, "west": 10.0, "north": 45.0, "east": 30.0},  # empty lat
    {"south": 45.0, "west": 10.0, "north": 45.5, "east": 30.0},  # sub-degree drawn extent
    {"south": -90.0, "west": 0.0, "north": 11.0, "east": 30.0},  # 101 deg tall
    {"south": 0.0, "west": 0.0, "north": 10.0, "east": 120.0},  # over 100 deg wide
    {"south": -91.0, "west": 0.0, "north": 10.0, "east": 10.0},  # latitude out of range
    {"south": 0.0, "west": -181.0, "north": 10.0, "east": 10.0},  # longitude out of range
    {"south": 0.0, "west": 0.0, "north": 10.0, "east": 10.0, "extra": 1},  # extra="forbid"
])
def test_bad_bbox_is_refused(box):
    with pytest.raises(ValueError):
        BBox(**box)


def test_region_and_bbox_are_exclusive():
    box = BBox(south=45.0, west=10.0, north=55.0, east=30.0)
    with pytest.raises(ValueError, match="either region or bbox"):
        RenderRequest(date="2005-05-20", region="europe", bbox=box)
    assert RenderRequest(date="2005-05-20", bbox=box).region == "europe"


def test_bbox_region_snaps_outward_and_never_takes_a_preset_name():
    area = C.bbox_region(45.1, 10.1, 54.9, 29.9)
    assert (area.lat0, area.lon0, area.lat1, area.lon1) == (45.0, 10.0, 55.0, 30.0)
    assert area.name.startswith("bbox:") and area.name not in C.REGIONS


def test_distinct_areas_never_share_a_render_token_or_a_field_key():
    import datetime as dt

    when = dt.datetime(2005, 5, 20, 12)
    europe = RenderSpec.build(date="2005-05-20", time=12, region="europe",
                              orientation="landscape", layers=["coast"], cities=[])
    small = RenderSpec.build(date="2005-05-20", time=12, region="europe",
                             orientation="landscape", layers=["coast"], cities=[],
                             bbox=(45.0, 10.0, 55.0, 30.0))
    other = RenderSpec.build(date="2005-05-20", time=12, region="europe",
                             orientation="landscape", layers=["coast"], cities=[],
                             bbox=(45.0, 10.0, 55.0, 31.0))
    tokens = {europe.token(), small.token(), other.token()}
    assert len(tokens) == 3
    assert small.token() == RenderSpec.build(
        date="2005-05-20", time=12, region="europe", orientation="landscape",
        layers=["coast"], cities=[], bbox=(45.0, 10.0, 55.0, 30.0)).token()
    assert small.area().name != europe.area().name
    assert field_cache_key(when, small.area(), "mslp_hpa") != field_cache_key(
        when, europe.area(), "mslp_hpa")
