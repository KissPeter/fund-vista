"""Pinned ribbon palettes. Colour choice never touches sheet geometry."""

from __future__ import annotations

import colorsys
import random

from backend.ribbon.config import RAINBOW_HEX, STABILIO_HEX
from backend.ribbon.schemas import PaletteName


def _resample(colors: tuple[str, ...], count: int) -> list[str]:
    """Evenly sample ``count`` colours from the pinned array, endpoints kept."""
    if count == 1:
        return [colors[0]]
    last = len(colors) - 1
    return [colors[round(i * last / (count - 1))] for i in range(count)]


def colors_for(palette: PaletteName, strands: int, seed: int) -> list[str]:
    """Palette hexes in strand order: index 0 is the left edge, index -1 the right."""
    if palette == "stabilo":
        return list(STABILIO_HEX)
    if palette == "rainbow":
        return _resample(RAINBOW_HEX, strands)
    if palette == "seed":
        rng = random.Random(seed)
        out: list[str] = []
        for index in range(strands):
            span = index / (strands - 1) if strands > 1 else 0.0
            hue = (span + rng.uniform(-0.04, 0.04)) % 1.0
            saturation = rng.uniform(0.62, 0.88)
            value = rng.uniform(0.72, 0.98)
            red, green, blue = colorsys.hsv_to_rgb(hue, saturation, value)
            out.append(f"#{int(red * 255):02x}{int(green * 255):02x}{int(blue * 255):02x}")
        return out
    raise ValueError(f"unknown ribbon palette {palette!r}")
