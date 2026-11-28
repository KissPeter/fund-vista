"""Pinned constants and cache settings for the ribbon pattern generator.

The geometry contract lives here: one user unit is ``UNIT_MM`` millimetres,
the canvas is fixed A4 portrait and the lattice pitch is derived from the
pinned millimetre pitch. No request may change these values.
"""

from __future__ import annotations

from pydantic_settings import BaseSettings, SettingsConfigDict

#: One SVG user unit in millimetres (210 mm / 700 units, 297 mm / 990 units).
UNIT_MM = 0.3
CANVAS_MM = (210, 297)
CANVAS_UNITS = (700, 990)
PITCH_MM = 4.8
PITCH_UNITS = PITCH_MM / UNIT_MM

BACKTRACKS = 60
MAX_TRIES = 12
CPU_BUDGET_S = 20.0
PINCH_MIN = 0.20
PINCH_MAX = 0.45

#: Collision radii (user units). ``R_EDGE`` is ``0.4 * PITCH_UNITS``.
R_EDGE_FACTOR = 0.4
RECENCY_FACTOR = 1.4

#: Pinned STABILO Pen 68 colours (yellow, red, blue, green, brown, black).
STABILIO_HEX = ("#f4d03f", "#e74c3c", "#3498db", "#2ecc71", "#8e5a2b", "#1a1a1a")
#: Pinned Rainbow colours (red, orange, yellow, green, cyan, blue, violet).
RAINBOW_HEX = ("#e74c3c", "#f39c12", "#f1c40f", "#2ecc71", "#1abc9c", "#3498db", "#9b59b6")


class RibbonSettings(BaseSettings):
    """Knobs for the ribbon render cache (env prefix ``RIBBON_``)."""

    model_config = SettingsConfigDict(
        env_prefix="RIBBON_",
        env_ignore_empty=True,
    )

    cache_ttl_hours: int = 24
    max_cached_bytes: int = 32 * 1024 * 1024
    compress_min_bytes: int = 4 * 1024


settings = RibbonSettings()
