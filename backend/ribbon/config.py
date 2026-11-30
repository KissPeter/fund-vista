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
#: Narrowest width scale a ``Pinch`` may reach (pen-pixel-shop #1480 D4,
#: refined 2026-11-30 after measuring the shipped ramp). At scale ``s`` the
#: static gap between neighbouring strands is ``PITCH_UNITS * s`` against a
#: ``pen_tip_mm / UNIT_MM`` (3.333) stroke, but the RAMP IN moves every lane
#: toward the centre by up to ``half_ribbon * (1 - s)`` user units, and when
#: that happens over a short distance the drawn lines tilt: the PERPENDICULAR
#: gap between adjacent lines is ``PITCH_UNITS * s / sqrt(1 + v^2)`` where
#: ``v`` is the lane shift per unit of path. With this floor (static gap
#: 11.2), the largest pinned strand count (10: outermost lane shift 21.6)
#: and the pinned 30-45 unit pinch length (the ramp is a third = 10-15 units,
#: v <= 2.16), the closest approach stays >= 4.7 units - comfortably above
#: the 3.333-unit stroke, so strands NEVER touch outside the deliberate
#: weave crossings. (0.55, the first post-collapse floor, left adjacent
#: lines 1.9 units apart at 10 strands during the ramp: rejected.)
PINCH_MIN = 0.70
#: Shallowest pinch scale is capped here. The clamp interval MUST stay valid
#: (``PINCH_MIN <= PINCH_MAX``); the ribbon still visibly narrows
#: (gap 11.2 units against 16.0 at full width) over a long smooth neck.
PINCH_MAX = 0.80
#: Strand entry stagger along the centre line, in user units per strand index
#: (pen-pixel-shop #1480, owner decision 2026-11-30): the six strand starts
#: MUST read as six SEPARATE parallel line ends spread in both x and y (like
#: the ribbon's end), never as one bar/comb on the line perpendicular to the
#: travel. Strand ``k`` therefore starts ``k * START_STAGGER_UNITS`` further
#: along the shared centre line. The per-strand amount is FIXED, so the total
#: start spread grows with the strand count (6 strands: 200 units, 10: 360);
#: 40 units is 2.5 lattice pitches, enough to break the common line without
#: turning the start into a long ladder. It is pure geometry: the collision
#: grid and the laid ink are unchanged, only where each drawn line begins.
START_STAGGER_UNITS = 40.0

#: Which lane each strand blends toward inside a weave ``swap`` (pen-pixel-
#: shop #1480 refinement, owner: the crossing MUST read as a two-strand X,
#: not a bundle of all six). ``"pair"``: neighbouring lanes trade (0<->1,
#: 2<->3, 4<->5), so a weave shows isolated, readable X's (a braid) and the
#: strand order is recovered at the move's end; an odd strand count leaves
#: the last strand in place. ``"mirror"``: the plain order fully reverses
#: (k <-> K-1-k) - every strand crosses every other one in the same short
#: region, which renders as a knot (rejected by the owner's 2026-11-30
#: inspection). The pin lives in config so the cache key follows it.
WEAVE_SWAP = "pair"

#: Curve radius multipliers of the lattice spacing (F-011 wider curves). The
#: first entry of each pair is the original pinned radius, the second the wide
#: variant the walk may sample.
ARC_RADIUS_MULTS: tuple[float, ...] = (1.0, 2.0)
UTURN_RADIUS_MULTS: tuple[float, ...] = (0.5, 1.0)

#: Lateral shifts a diagonal S-curve may produce, in lattice lane units.
SWEEP_LANES: tuple[int, ...] = (1, 2)

#: Straight run length range, user units (0.3 mm each). The shipped walk used a
#: 1-4 unit dither that always fitted, so it absorbed every jam the ribbon met
#: and the turn variants never fired. A run that can actually be blocked lets
#: the sweep, the wide radii and the crossing moves do their job, and it carries
#: ink across the sheet.
STRAIGHT_MIN_UNITS = 3.0
STRAIGHT_MAX_UNITS = 18.0

#: Collision radii (user units). ``R_EDGE`` is ``0.4 * PITCH_UNITS``.
R_EDGE_FACTOR = 0.4
RECENCY_FACTOR = 1.4

#: Pinned STABILO Pen 68 colours (yellow, red, blue, green, brown, violet).
#: The back strand is violet, not black (pen-pixel-shop #1480 D3, owner
#: decision 2026-11-30): the buyer's last strand MUST read as a colour.
STABILIO_HEX = ("#f4d03f", "#e74c3c", "#3498db", "#2ecc71", "#8e5a2b", "#9b59b6")
#: Pinned Rainbow colours (red, orange, yellow, green, cyan, blue, violet).
RAINBOW_HEX = ("#e74c3c", "#f39c12", "#f1c40f", "#2ecc71", "#1abc9c", "#3498db", "#9b59b6")
#: Colour NAMES aligned index-for-index with the pinned hex arrays
#: (pen-pixel-shop #1480, owner decision 2026-11-30). The ribbon render names
#: each strand group ``<1-based index>-<name>`` so the buyer can print one
#: line at a time and the fulfillment mapper can recover the strand index
#: from the id. Adding or renaming a colour MUST update both the hex array
#: and the name array, and the group-id pattern in
#: ``backend/penplot/svg_vector.py`` (a test pins the sync).
STABILIO_NAMES = ("yellow", "red", "blue", "green", "brown", "violet")
RAINBOW_NAMES = ("red", "orange", "yellow", "green", "cyan", "blue", "violet")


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
