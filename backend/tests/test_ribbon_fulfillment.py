"""Ribbon multi-ink fulfillment: grouped mapper, four-pen cycle and passes."""

from __future__ import annotations

import re
import time
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from backend.fulfillment import ink_split
from backend.fulfillment import router as fulfillment_router
from backend.fulfillment.schemas import InkSplitRequest
from backend.penplot import tokens as design_tokens
from backend.penplot.schemas import ConvertParams
from backend.ribbon.config import STABILIO_NAMES
from backend.ribbon.palette import names_for
from backend.tests.helpers import TEST_HMAC_SECRET

BODY = {
    "seed": 20261128,
    "palette": "rainbow",
    "strands": 6,
    "tries": 2,
    "pen_tip_mm": 1.0,
    "copies_per_strand": 2,
    "offset_mm": 0.5,
}

#: The strand groups of a six-strand draft, in the owner-pinned id shape
#: ``<1-based index>-<colour name>`` (pen-pixel-shop #1480).
GROUP_IDS = [f"{k + 1}-{name}" for k, name in enumerate(STABILIO_NAMES)]


def _token() -> dict:
    design_id = "a" * 64
    exp = int(time.time()) + 3600
    return {
        "design_id": design_id,
        "exp": exp,
        "sig": design_tokens.sign_design_token(
            design_id=design_id, exp=exp, secret=TEST_HMAC_SECRET
        ),
    }


def _draft() -> str:
    parts = ['<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 700 990" width="210mm" height="297mm">']
    for k in range(5, -1, -1):
        parts.append(
            f'<g id="{GROUP_IDS[k]}" fill="none" stroke="#3498db" stroke-width="1">'
            f'<polyline points="10,{k * 10 + 10} 20,{k * 10 + 10}"/></g>'
        )
    parts.append("</svg>")
    return "\n".join(parts) + "\n"


def test_ribbon_kind_validates_through_ink_split_request():
    request = InkSplitRequest(
        design=_token(), kind="ribbon",
        params={"kind": "ribbon", **BODY}, inks={"pen": "black"},
    )
    assert request.kind == "ribbon"


def test_ribbon_rejects_the_pink_pen():
    with pytest.raises(ValidationError, match="pink"):
        InkSplitRequest(
            design=_token(), kind="ribbon",
            params={"kind": "ribbon", **BODY}, inks={"pen": "pink"},
        )


def test_parse_params_uses_the_ribbon_render_schema():
    parsed = fulfillment_router._parse_params("ribbon", {"kind": "ribbon", **BODY})
    assert isinstance(parsed, type(fulfillment_router.RibbonRenderRequest(**BODY)))
    assert parsed.seed == BODY["seed"]
    refused = fulfillment_router._parse_params("ribbon", {"seed": -1})
    assert refused.status_code == 422


def test_white_paper_yields_four_distinct_pen_passes():
    mapper = fulfillment_router._ribbon_mapper(SimpleNamespace(pen="black"))
    files = ink_split.split_by_ink(_draft(), mapper)
    assert sorted(f.ink for f in files) == ["black", "blue", "green", "red"]
    for pass_file in files:
        assert pass_file.hex == ink_split.INK_HEX[pass_file.ink]
    # One group per strand, id "<1-based index>-<colour name>" (#1480); the
    # distinct-pen count on white paper stays exactly four.
    assert sorted(layer for f in files for layer in f.layers) == sorted(GROUP_IDS)


def test_new_group_ids_resolve_the_legacy_pen_cycle():
    """#1480: the mapper recovers the strand index from ``<i>-<colour>``, and
    strand ``k`` MUST get the pen the old ``ribbon-<k>`` id gave it (the
    1-based index token maps back as ``k = i - 1``). Purchased designs keep
    their stored ``ribbon-<k>`` bytes, so the legacy shape MUST still map."""
    for k, name in enumerate(STABILIO_NAMES):
        assert ink_split.ribbon_group_ink(f"{k + 1}-{name}", "black") == \
            ink_split.ribbon_group_ink(f"ribbon-{k}", "black")
    assert [ink_split.ribbon_group_ink(gid, "black") for gid in GROUP_IDS] == [
        "black", "red", "blue", "green", "black", "red"]
    assert ink_split.ribbon_group_ink("6-violet", "white") == "white"
    # Non-ribbon groups keep riding the buyer's Pen ink.
    assert ink_split.ribbon_group_ink("runways", "black") == "black"
    assert ink_split.ribbon_group_ink("", "black") == "black"


def test_black_and_electric_blue_paper_collapse_to_one_white_pass():
    for pen in ("white",):
        mapper = fulfillment_router._ribbon_mapper(SimpleNamespace(pen=pen))
        files = ink_split.split_by_ink(_draft(), mapper)
        assert len(files) == 1
        assert files[0].ink == "white"
        assert files[0].hex == ink_split.INK_HEX["white"]
        assert len(files[0].layers) == 6


def test_composite_convert_keeps_ribbon_groups():
    params = ConvertParams().model_copy(update={
        "methods": ["hatch"], "layer_groups": False, "runway_ink_group": True,
    })
    converted = fulfillment_router._composite_convert(params, "ribbon")
    assert converted.methods == ["contour"]
    assert converted.layer_groups is True
    assert converted.runway_ink_group is False
    # Existing kinds keep their own overrides.
    airport = fulfillment_router._composite_convert(params, "airport")
    assert airport.runway_ink_group is True and airport.layer_groups is False
    traffic = fulfillment_router._composite_convert(params, "traffic")
    assert traffic.runway_ink_group is False and traffic.layer_groups is True


def test_composite_style_colours_and_labels_each_ribbon_group():
    mapper = fulfillment_router._ribbon_mapper(SimpleNamespace(pen="black"))
    composite = ink_split.InkFile(ink="composite", layers=list(GROUP_IDS))
    colors, labels = fulfillment_router._composite_style(
        composite, mapper, "ribbon", "black",
        ConvertParams().model_copy(update={"layer_groups": True}),
    )
    # #1480: the id index is the strand position, so the four-pen cycle lands
    # on the same strands as the old ``ribbon-<k>`` ids did.
    assert colors["1-yellow"] == ink_split.INK_HEX["black"]
    assert colors["2-red"] == ink_split.INK_HEX["red"]
    assert colors["3-blue"] == ink_split.INK_HEX["blue"]
    assert colors["4-green"] == ink_split.INK_HEX["green"]
    assert colors["5-brown"] == ink_split.INK_HEX["black"]
    assert colors["6-violet"] == ink_split.INK_HEX["red"]
    assert labels["2-red"] == "red pen (2-red)"


def test_ribbon_ink_split_over_http_delivers_one_coloured_composite(http_client):
    """A raster convert cannot flatten the named pen groups of the ribbon.

    The buyer may send ``hatch`` with ``layer_groups`` off: the fulfillment
    path MUST force the vector path and rebuild all six ``<index>-<colour>``
    groups (#1480) with their four-pen colours before delivering the one
    layered sheet.
    """
    imported = http_client.post("/v1/ribbon/import", json=BODY)
    assert imported.status_code == 200, imported.text
    design_id = imported.json()["image_id"]
    exp = int(time.time()) + 3600
    request = {
        "design": {
            "design_id": design_id, "exp": exp,
            "sig": design_tokens.sign_design_token(
                design_id=design_id, exp=exp, secret=TEST_HMAC_SECRET
            ),
        },
        "kind": "ribbon",
        "params": {"kind": "ribbon", **BODY},
        "inks": {"pen": "black"},
        "convert": {
            "methods": ["hatch"],
            "layer_groups": False,
            "runway_ink_group": True,
        },
    }
    resp = http_client.post("/v1/fulfill/ink-split", json=request)
    assert resp.status_code == 200, resp.text
    data = resp.json()
    files = data["files"]
    assert len(files) == 1
    composite = files[0]
    assert composite["ink"] == "composite"
    # The delivered sheet carries the owner-pinned group ids: the render's
    # 1-based index and the palette colour name (#1480).
    expected_ids = [
        f"{k + 1}-{name}"
        for k, name in enumerate(names_for("rainbow", 6, BODY["seed"]))
    ]
    assert set(composite["layers"]) == set(expected_ids)
    svg = composite["svg"]
    assert svg.startswith("<svg") and 'width="210' in svg
    assert "runway-ink" not in svg
    expected_hex = {
        ink_split.ribbon_group_ink(gid, "black"): ink_split.INK_HEX[
            ink_split.ribbon_group_ink(gid, "black")
        ]
        for gid in expected_ids
    }
    assert set(re.findall(r'stroke="(#[0-9a-fA-F]{6})"', svg)) == set(expected_hex.values())
    for gid in expected_ids:
        ink = ink_split.ribbon_group_ink(gid, "black")
        assert f'inkscape:label="{ink} pen ({gid})"' in svg
