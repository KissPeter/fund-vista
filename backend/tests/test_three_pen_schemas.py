"""Strict wire-schema contract for the three-pen design request."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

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

WIRE_KEYS = tuple(BOOT_BODY)


def _parse(**overrides):
    return ThreePenDesignRequest(**{**BOOT_BODY, **overrides})


def _rejects(**overrides):
    with pytest.raises(ValidationError):
        _parse(**overrides)


def test_boot_body_is_the_only_accepted_wire_shape():
    parsed = _parse()
    assert parsed.model_dump(mode="json") == BOOT_BODY
    assert tuple(parsed.model_dump(mode="json")) == WIRE_KEYS
    assert len(parsed.model_dump(mode="json")) == 10


def test_unknown_fields_are_rejected():
    _rejects(foo=1)


def test_non_white_paper_is_rejected():
    _rejects(paper="electric-blue")


@pytest.mark.parametrize("pen", ["pink", "orange"])
def test_unknown_pen_is_rejected(pen):
    _rejects(pen=pen)


@pytest.mark.parametrize(
    ("field", "low_ok", "low_bad", "high_ok", "high_bad"),
    [
        ("nodes", 12, 11, 60, 61),
        ("square_mm", 8, 7, 26, 27),
        ("links", 0, -1, 12, 13),
        ("circles_pct", 0, -1, 100, 101),
        ("nested_pct", 0, -1, 100, 101),
    ],
)
def test_each_control_bound_is_a_hard_limit(field, low_ok, low_bad, high_ok, high_bad):
    assert _parse(**{field: low_ok}).model_dump(mode="json")[field] == low_ok
    assert _parse(**{field: high_ok}).model_dump(mode="json")[field] == high_ok
    _rejects(**{field: low_bad})
    _rejects(**{field: high_bad})


def test_seed_must_be_a_literal_uint32():
    for bad in (-1, 4294967296, "417", None):
        _rejects(seed=bad)
    for good in (0, 4294967295):
        assert _parse(seed=good).seed == good


def test_marks_must_stay_true():
    _rejects(marks=False)


@pytest.mark.parametrize(
    "overrides",
    [
        {"pen": "blue", "third_pen": "blue"},
        {"pen": "blue", "secondary_pen": "red", "third_pen": "red"},
        {"pen": "blue", "secondary_pen": "green"},
    ],
)
def test_duplicate_layer_pens_are_rejected_as_validation_errors(overrides):
    with pytest.raises(ValueError):
        ThreePenDesignRequest(**overrides)
