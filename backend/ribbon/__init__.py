"""Ribbon pattern custom design (``/v1/ribbon``).

The backend owns the pinned A4 geometry, seeded walk, palette, SVG markup and
multi-ink mapping. The shop only sends render parameters and serves the
backend's cached draft URL.
"""

from __future__ import annotations

from backend.ribbon.router import router as ribbon_router

__all__ = ["ribbon_router"]
