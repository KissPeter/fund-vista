"""Strict ribbon wire schema: uint32 seed, ranges and strand pinning."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from backend.ribbon.schemas import PALETTE_STRANDS_FIXED, RenderRequest


def _body(**overrides):
    body = {"seed": 20261128}
    body.update(overrides)
    return body


def test_unknown_field_is_rejected():
    with pytest.raises(ValidationError):
        RenderRequest(**_body(width=700))


def test_crossings_defaults_to_off_and_is_opt_in():
    """The clean reference ribbon is the default; crossings MUST be demanded."""
    assert RenderRequest(**_body()).crossings is False
    assert RenderRequest(**_body(crossings=False)).crossings is False
    assert RenderRequest(**_body(crossings=True)).crossings is True


def test_crossings_is_documented_on_the_wire_schema():
    assert RenderRequest.model_json_schema()["properties"]["crossings"]["default"] is False


@pytest.mark.parametrize("value", ["maybe", {"a": 1}, [True], object(), 2])
def test_crossings_rejects_a_non_boolean(value):
    with pytest.raises(ValidationError):
        RenderRequest(**_body(crossings=value))


def test_crossings_does_not_touch_the_pinned_geometry_fields():
    """The gate is a vocabulary switch: sheet, ink and strand count stay fixed."""
    body = RenderRequest(**_body(crossings=True))
    assert (body.strands, body.copies_per_strand, body.offset_mm) == (6, 2, 0.5)


@pytest.mark.parametrize("seed", [-1, 4294967296])
def test_seed_bounds_are_uint32(seed):
    with pytest.raises(ValidationError):
        RenderRequest(**_body(seed=seed))


@pytest.mark.parametrize(
    "field,value",
    [
        ("palette", "unknown"),
        ("strands", 2), ("strands", 11),
        ("tries", 0), ("tries", 13),
        ("pen_tip_mm", 0.1), ("pen_tip_mm", 3.1),
        ("copies_per_strand", 0), ("copies_per_strand", 5),
        ("offset_mm", -0.1), ("offset_mm", 2.1),
    ],
)
def test_other_out_of_range_values_are_rejected(field, value):
    with pytest.raises(ValidationError):
        RenderRequest(**_body(**{field: value}))


def test_stabilo_forces_six_strands_and_emits_warning():
    body = RenderRequest(**_body(palette="stabilo", strands=10))
    assert body.strands == 6
    assert body.warnings() == [PALETTE_STRANDS_FIXED]

    other = RenderRequest(**_body(palette="rainbow", strands=10))
    assert other.strands == 10
    assert other.warnings() == []
