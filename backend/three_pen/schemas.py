"""Strict wire schemas for /v1/three-pen."""

from __future__ import annotations

import hashlib
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from backend.penplot.schemas import ComposeContextTable, ComposeLayout
from backend.three_pen.config import (
    ALLOWED_PENS,
    CIRCLES_PCT_DEFAULT,
    LINKS_DEFAULT,
    LINKS_MAX,
    LINKS_MIN,
    NESTED_PCT_DEFAULT,
    NODES_DEFAULT,
    NODES_MAX,
    NODES_MIN,
    PCT_MAX,
    PCT_MIN,
    RIGHT_ANGLE_DEFAULT,
    SEED_DEFAULT,
    SEED_MAX,
    SQUARE_MM_DEFAULT,
    SQUARE_MM_MAX,
    SQUARE_MM_MIN,
)

ThreePenPen = Literal["black", "red", "blue", "green"]


class ThreePenDesignRequest(BaseModel):
    """One deterministic three-pen design render request."""

    model_config = ConfigDict(extra="forbid", strict=True)

    seed: int = Field(default=SEED_DEFAULT, ge=0, le=SEED_MAX)
    paper: Literal["white"] = "white"
    pen: ThreePenPen = "blue"
    secondary_pen: ThreePenPen | None = Field(default=None, exclude_if=lambda v: v is None)
    third_pen: ThreePenPen | None = Field(default=None, exclude_if=lambda v: v is None)
    nodes: int = Field(default=NODES_DEFAULT, ge=NODES_MIN, le=NODES_MAX)
    square_mm: float = Field(default=SQUARE_MM_DEFAULT, ge=SQUARE_MM_MIN, le=SQUARE_MM_MAX)
    links: int = Field(default=LINKS_DEFAULT, ge=LINKS_MIN, le=LINKS_MAX)
    circles_pct: int = Field(default=CIRCLES_PCT_DEFAULT, ge=PCT_MIN, le=PCT_MAX)
    nested_pct: int = Field(default=NESTED_PCT_DEFAULT, ge=PCT_MIN, le=PCT_MAX)
    right_angle: bool = RIGHT_ANGLE_DEFAULT
    marks: Literal[True] = True

    @field_validator("square_mm")
    @classmethod
    def _square_mm_integer_steps(cls, value: float) -> float:
        if not float(value).is_integer():
            raise ValueError("square_mm must be an integer millimetre value")
        return float(int(value))

    @field_validator("pen")
    @classmethod
    def _pen_allowed(cls, value: str) -> str:
        if value not in ALLOWED_PENS:
            raise ValueError("unsupported pen")
        return value

    @model_validator(mode="after")
    def _pens_distinct(self) -> ThreePenDesignRequest:
        from backend.three_pen.render import map_layer_inks

        map_layer_inks(self.pen, self.secondary_pen, self.third_pen)
        return self


class DesignToken(BaseModel):
    model_config = ConfigDict(extra="forbid")

    design_id: str
    exp: int
    sig: str


class ThreePenComposeBody(BaseModel):
    """Canonical compose body minus artwork and ink, as committed in the sidecar.

    The shop MUST spread this body into `POST /v1/compose-sheet` and add only
    `artwork="inline"` and `ink_hex="#000000"`. `svg` is the committed plot SVG.
    """

    model_config = ConfigDict(extra="forbid", strict=True)

    svg: str = Field(min_length=1)
    artworks: None = None
    layout: ComposeLayout
    lines: list[str]
    context_table: ComposeContextTable
    preview: Literal["svg"] = "svg"
    store: Literal[False] = False
    paper: None = None
    pen: None = None
    runway: None = None


class ThreePenDesignResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    seed: int
    paper: Literal["white"]
    pen: ThreePenPen
    geometry_version: str
    layer_inks: dict[str, ThreePenPen]
    warnings: list[str] = Field(default_factory=list)
    placed: int
    sheet_url: str
    design: DesignToken
    preview_url: str
    layout_key: str
    cache_hit: bool


class ThreePenCommittedDesign(BaseModel):
    """Server-side committed body returned only for a valid token triple."""

    model_config = ConfigDict(extra="forbid")

    design_id: str
    body: ThreePenDesignRequest
    geometry_version: str
    layer_inks: dict[str, ThreePenPen]
    plot_svg_sha256: str
    plot_svg: str
    compose_body: ThreePenComposeBody
    sheet_url: str
    preview_url: str
    layout_key: str

    @field_validator("plot_svg_sha256")
    @classmethod
    def _hash_is_lowercase_hex(cls, value: str) -> str:
        if not re.fullmatch(r"[0-9a-f]{64}", value):
            raise ValueError("plot_svg_sha256 must be 64 lowercase hex characters")
        return value

    @field_validator("plot_svg")
    @classmethod
    def _plot_svg_nonempty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("plot_svg must not be empty")
        return value

    @model_validator(mode="after")
    def _verify_committed_plot(self) -> "ThreePenCommittedDesign":
        if hashlib.sha256(self.plot_svg.encode("utf-8")).hexdigest() != self.plot_svg_sha256:
            raise ValueError("committed plot SVG hash mismatch")
        return self
