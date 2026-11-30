"""Pinned constants for the three-pen pattern generator.

The geometry contract is fixed by docs/three-pen-pattern-design.md. No request
MAY change sheet size, margin, mark offset, stroke width or paper.
"""

from __future__ import annotations

from pydantic_settings import BaseSettings, SettingsConfigDict

# Fixed A4 portrait sheet, mm.
SHEET_W_MM = 210.0
SHEET_H_MM = 297.0
MARGIN_MM = 15.0
MARK_OFFSET_MM = 10.0
MARK_HALF_MM = 3.0
STROKE_MM = 0.4

# Geometry bounds / defaults (section 2).
SEED_DEFAULT = 417
SEED_MAX = 4294967295
NODES_MIN = 12
NODES_MAX = 60
NODES_DEFAULT = 24
SQUARE_MM_MIN = 8.0
SQUARE_MM_MAX = 26.0
SQUARE_MM_DEFAULT = 18.0
LINKS_MIN = 0
LINKS_MAX = 12
LINKS_DEFAULT = 6
PCT_MIN = 0
PCT_MAX = 100
CIRCLES_PCT_DEFAULT = 60
NESTED_PCT_DEFAULT = 40
RIGHT_ANGLE_DEFAULT = True
MARKS_DEFAULT = True

PAPER = "white"
ALLOWED_PENS = ("black", "red", "blue", "green")
DEFAULT_PEN = "blue"
# Cyclic order after the primary: the next two entries give layers 2 and 3.
THREE_PEN_INK_ORDER = ("blue", "red", "green", "black")

# Stable layer identities and draw order from the reference generator.
LAYER_IDS = ("three-pen-blue", "three-pen-pink", "three-pen-orange")
LAYER_SOURCE_NAMES = ("blue", "pink", "orange")

# Boot body replayed by the warmer (byte-stable; canonical key order).
BOOT_BODY = (
    '{"circles_pct":60,"links":6,"marks":true,"nested_pct":40,"nodes":24,'
    '"paper":"white","pen":"blue","right_angle":true,"seed":417,"square_mm":18}'
)


class ThreePenSettings(BaseSettings):
    """Cache settings for three-pen render artifacts (env prefix THREE_PEN_)."""

    model_config = SettingsConfigDict(env_prefix="THREE_PEN_", env_ignore_empty=True)

    cache_ttl_hours: int = 24
    max_cached_bytes: int = 32 * 1024 * 1024
    compress_min_bytes: int = 4 * 1024


settings = ThreePenSettings()
