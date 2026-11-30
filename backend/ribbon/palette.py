"""Pinned ribbon palettes. Colour choice never touches sheet geometry.

Three palette names are on the wire. ``stabilo`` and ``rainbow`` are PINNED
arrays: they are deterministic but NOT seed-driven, and an unchanged array is
the point of them. ``seed`` is the seed-driven one: the whole ramp is derived
from the seed as one centre colour plus mirrored offsets to both sides.

The mirrored rule (pen-pixel-shop #1475): every strand takes its hue,
saturation and value as an offset from the centre colour, and the offsets are
antisymmetric about the middle of the ribbon (see :func:`mirrored_offsets`).
With the pinned even strand count of six there is no middle strand, so the
centre is virtual and sits between the two middle strands: the six hues land
at half-step, one-and-a-half step and two-and-a-half step offsets from it.
"""

from __future__ import annotations

import colorsys
import random

from backend.ribbon.config import (
    RAINBOW_HEX,
    RAINBOW_NAMES,
    STABILIO_HEX,
    STABILIO_NAMES,
)
from backend.ribbon.schemas import PaletteName

#: Centre-colour sampling window of the seed palette (HSV).
SEED_CENTRE_HUE = (0.0, 1.0)
SEED_CENTRE_SATURATION = (0.62, 0.88)
SEED_CENTRE_VALUE = (0.72, 0.96)

#: Half-span the outermost strand may move away from the centre (HSV).
SEED_HUE_SPAN = (0.06, 0.17)
SEED_SATURATION_SPAN = (0.05, 0.16)
SEED_VALUE_SPAN = (0.04, 0.12)

#: Hard HSV bounds the ramp MUST NOT leave, so no strand clamps unequally.
SEED_SATURATION_LIMITS = (0.35, 0.99)
SEED_VALUE_LIMITS = (0.50, 0.99)


def _resample(colors: tuple[str, ...], count: int) -> list[str]:
    """Evenly sample ``count`` colours from the pinned array, endpoints kept."""
    if count == 1:
        return [colors[0]]
    last = len(colors) - 1
    return [colors[round(i * last / (count - 1))] for i in range(count)]


def mirrored_offsets(strands: int) -> list[float]:
    """Centre-relative strand positions, antisymmetric about the middle.

    Six strands give ``[-2.5, -1.5, -0.5, 0.5, 1.5, 2.5]``: a virtual centre
    between the two middle strands, mirrored half-step offsets on both sides.
    An odd count puts one strand exactly on the centre.
    """
    if strands < 1:
        raise ValueError("strands must be at least 1")
    return [index - (strands - 1) / 2 for index in range(strands)]


def seed_centre(seed: int) -> tuple[float, float, float]:
    """The seed-derived ``(hue, saturation, value)`` centre of the ramp.

    These are the first three draws of the palette stream, so the centre and the
    ramp always agree (see :func:`seed_ramp`).
    """
    rng = random.Random(seed)
    hue = rng.uniform(*SEED_CENTRE_HUE)
    saturation = rng.uniform(*SEED_CENTRE_SATURATION)
    value = rng.uniform(*SEED_CENTRE_VALUE)
    return hue, saturation, value


def seed_ramp(strands: int, seed: int) -> tuple[tuple[float, float, float], ...]:
    """HSV of every strand: the centre colour plus mirrored offsets.

    Each span is shrunk, symmetrically, so the whole ramp stays inside
    ``SEED_*_LIMITS``: a strand at offset ``+o`` and its mirror at ``-o`` then
    move exactly the same distance from the centre in both directions.
    """
    rng = random.Random(seed)
    centre_hue, centre_saturation, centre_value = (
        rng.uniform(*SEED_CENTRE_HUE),
        rng.uniform(*SEED_CENTRE_SATURATION),
        rng.uniform(*SEED_CENTRE_VALUE),
    )
    # Hue is circular, so its span needs no window guard; saturation and value
    # are clamped by the sampled span instead, which keeps the mirror exact.
    hue_span = rng.uniform(*SEED_HUE_SPAN)
    saturation_span = _fit_span(
        rng.uniform(*SEED_SATURATION_SPAN), centre_saturation, SEED_SATURATION_LIMITS
    )
    value_span = _fit_span(
        rng.uniform(*SEED_VALUE_SPAN), centre_value, SEED_VALUE_LIMITS
    )
    hue_sign = rng.choice((-1.0, 1.0))
    saturation_sign = rng.choice((-1.0, 1.0))
    value_sign = rng.choice((-1.0, 1.0))

    offsets = mirrored_offsets(strands)
    outer = max(abs(offset) for offset in offsets) or 1.0
    ramp: list[tuple[float, float, float]] = []
    for offset in offsets:
        scale = offset / outer
        hue = (centre_hue + scale * hue_span * hue_sign) % 1.0
        saturation = centre_saturation + scale * saturation_span * saturation_sign
        value = centre_value + scale * value_span * value_sign
        ramp.append((hue, saturation, value))
    return tuple(ramp)


def _fit_span(span: float, centre: float, limits: tuple[float, float]) -> float:
    """Largest half-span, at most ``span``, that keeps both ends inside limits."""
    return max(0.0, min(span, centre - limits[0], limits[1] - centre))


def _hex(hue: float, saturation: float, value: float) -> str:
    red, green, blue = colorsys.hsv_to_rgb(hue % 1.0, saturation, value)
    return f"#{int(red * 255):02x}{int(green * 255):02x}{int(blue * 255):02x}"


def colors_for(palette: PaletteName, strands: int, seed: int) -> list[str]:
    """Palette hexes in strand order: index 0 is the left edge, index -1 the right.

    ``seed`` only decides anything for the seed-driven ``seed`` palette; the
    pinned ``stabilo`` and ``rainbow`` arrays ignore it.
    """
    if palette == "stabilo":
        return list(STABILIO_HEX)
    if palette == "rainbow":
        return _resample(RAINBOW_HEX, strands)
    if palette == "seed":
        return [_hex(*hsv) for hsv in seed_ramp(strands, seed)]
    raise ValueError(f"unknown ribbon palette {palette!r}")


def names_for(palette: PaletteName, strands: int, seed: int) -> list[str]:
    """Colour NAMES in strand order, index-aligned with :func:`colors_for`.

    The ribbon render emits one group per strand, named
    ``<1-based index>-<name>`` (pen-pixel-shop #1480 owner decision), so a
    buyer can print each line and the fulfillment mapper can recover the
    strand index from the id. ``stabilo`` and ``rainbow`` use the pinned name
    tables, resampled exactly like their hex arrays; the seed-driven
    ``seed`` palette has no pinned colours, so it MUST fall back to the
    stable, seed-independent name ``hue-<k>`` (0-based strand index): the id
    stays unique and still carries the strand index.
    """
    if palette == "stabilo":
        return list(STABILIO_NAMES)
    if palette == "rainbow":
        return _resample(RAINBOW_NAMES, strands)
    if palette == "seed":
        return [f"hue-{k}" for k in range(strands)]
    raise ValueError(f"unknown ribbon palette {palette!r}")
