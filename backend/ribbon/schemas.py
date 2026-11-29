"""Strict wire schemas for ``/v1/ribbon``.

The request contains only render parameters. Canvas size, ink colour, paper
and title are fixed by the backend, so a client cannot inject sheet geometry.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, model_validator

PaletteName = Literal["stabilo", "rainbow", "seed"]

MAX_SEED = 4294967295
PALETTE_STRANDS_FIXED = "palette_strands_fixed"


class RenderRequest(BaseModel):
    """One deterministic ribbon draft. ``seed`` is an unsigned 32-bit integer.

    ``crossings`` defaults to false: the walk MUST NOT offer the ribbon-narrowing
    moves (twist, pinch) unless the client asks for them, so a default draft has
    no strand crossing. With the flag on, both moves join the candidates.
    """

    model_config = ConfigDict(extra="forbid")

    seed: int = Field(ge=0, le=MAX_SEED)
    palette: PaletteName = Field(default="stabilo")
    strands: int = Field(default=6, ge=3, le=10)
    tries: int = Field(default=6, ge=1, le=12)
    pen_tip_mm: float = Field(default=1.0, ge=0.2, le=3.0)
    copies_per_strand: int = Field(default=2, ge=1, le=4)
    offset_mm: float = Field(default=0.5, ge=0.0, le=2.0)
    crossings: bool = Field(default=False)

    _warnings: list[str] = PrivateAttr(default_factory=list)

    @model_validator(mode="after")
    def _pin_strands(self) -> RenderRequest:
        self._warnings = []
        if self.palette == "stabilo" and self.strands != 6:
            self.strands = 6
            self._warnings.append(PALETTE_STRANDS_FIXED)
        return self

    def warnings(self) -> list[str]:
        """Stable request-level warning codes (a copy, never the internal list)."""
        return list(self._warnings)


class RenderResponse(BaseModel):
    """Draft URL plus the counts the shop's stats table displays."""

    seed: int
    palette: str
    strands: int
    tries: int
    geometry_version: str
    path_counts: dict[str, int]
    svg_url: str
    warnings: list[str] = Field(default_factory=list)
    cache_hit: bool = False


class ImportResponse(BaseModel):
    """A ribbon SVG registered as a penplot image for ``POST /v1/convert``."""

    image_id: str
    seed: int
    palette: str
    strands: int
    path_counts: dict[str, int]
    warnings: list[str] = Field(default_factory=list)
