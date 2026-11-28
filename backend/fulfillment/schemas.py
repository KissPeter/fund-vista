"""Wire models of the fulfillment ink-split endpoint (fund-vista #147).

The consumer is the shop's fulfillment step (shop #1079): it sends the
order's design token (HMAC, same triple the buyer flow minted), the render
params persisted on the WordPress order line (the shop half landed as
``CartItem.renderParams`` - a flat JSON-safe record that embeds its
``kind`` marker) and the order's ink assignments (the #923 runway and the
#1078 traffic layer inks). Everything is re-validated server-side; nothing
about money or the customer passes through here.
"""

from __future__ import annotations

from typing import Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from backend.penplot.schemas import ConvertParams

#: The buyer-pickable inks (the runway ink set, issues #923/#1078) - every
#: assignment is one of these, or the Pen.
#: Green is the fourth ink of ``PAPER_PEN_MATRIX.white`` in the shop
#: (``src/lib/runway.ts`` ``RUNWAY_INK_HEX``), so a green runway / layer pick
#: is a valid order, not a 422.
InkName = Literal["black", "red", "blue", "green"]
#: The Pen itself may be white (electric-blue paper's single ink).
PenName = Literal["black", "red", "blue", "green", "white", "pink"]

#: The buyer's weather layer ink: a buyer-pickable ink, or ``auto`` (= Pen).
WeatherInkName = Literal["black", "red", "blue", "green", "auto"]

Kind = Literal["airport", "traffic", "pcb", "weather", "ribbon"]


class DesignToken(BaseModel):
    """The HMAC-signed design token triple (mirrors ``/v1/tokens``)."""

    model_config = ConfigDict(extra="forbid")

    design_id: str = Field(min_length=64, max_length=64, pattern=r"^[0-9a-fA-F]{64}$")
    exp: int = Field(gt=0)
    sig: str = Field(min_length=64, max_length=64, pattern=r"^[0-9a-fA-F]{64}$")


class InkAssignment(BaseModel):
    """The order's ink assignments: the Pen plus the explicit layer picks.

    Only *explicit* choices ride along (the #1078 cart contract): an absent
    runway / layer entry means "auto" - the layer uses the Pen ink.
    """

    model_config = ConfigDict(extra="forbid")

    pen: PenName
    runway: InkName | None = None
    layer_colors: dict[str, InkName] | None = None
    #: Weather layer inks (the weather design only); ``auto`` = the Pen.
    weather_layer_colors: dict[str, WeatherInkName] | None = None

    @field_validator("layer_colors")
    @classmethod
    def _known_layers(cls, v: dict[str, InkName] | None) -> dict[str, InkName] | None:
        if v is None:
            return v
        from backend.fulfillment.ink_split import TRAFFIC_WIRE_TO_SUFFIX

        unknown = sorted(set(v) - set(TRAFFIC_WIRE_TO_SUFFIX))
        if unknown:
            raise ValueError(f"unknown traffic layer id(s): {', '.join(unknown)}")
        return v

    @field_validator("weather_layer_colors")
    @classmethod
    def _known_weather_layers(
        cls, v: dict[str, WeatherInkName] | None
    ) -> dict[str, WeatherInkName] | None:
        if v is None:
            return v
        from backend.fulfillment.ink_split import WEATHER_PEN_LAYERS
        from backend.weather.config import LAYER_IDS

        unknown = sorted(set(v) - set(LAYER_IDS))
        if unknown:
            raise ValueError(f"unknown weather layer id(s): {', '.join(unknown)}")
        pen_only = sorted(set(v) & WEATHER_PEN_LAYERS)
        if pen_only:
            raise ValueError(
                f"weather layer(s) always ride the pen ink, no own ink: {', '.join(pen_only)}")
        return v


class InkSplitRequest(BaseModel):
    """Fulfillment request: token + kind + persisted render params + inks."""

    model_config = ConfigDict(extra="forbid")

    design: DesignToken
    kind: Kind
    #: The persisted render body (``CartItem.renderParams``). Validated
    #: against the kind's ``RenderRequest`` (``extra="forbid"``); the record's
    #: own ``kind`` marker key is tolerated and must agree.
    params: dict[str, object]
    #: The order's ink assignments. Required for airport and traffic; omitted
    #: for pcb, whose inks come from the render params the sheet was made with.
    inks: InkAssignment | None = None
    #: The convert params of the buyer's framed preview (page, title label,
    #: tables). When set, every pass is laid out on the sheet exactly like the
    #: preview and the Pen pass carries the frame, title band and tables, so
    #: the printable file matches what the buyer saw. Absent = the raw draft
    #: groups (legacy behaviour).
    convert: ConvertParams | None = None

    @field_validator("params")
    @classmethod
    def _params_shape(cls, v: dict[str, object]) -> dict[str, object]:
        marker = v.get("kind")
        if marker is not None and marker not in get_args(Kind):
            raise ValueError(
                "params.kind must be 'airport', 'traffic', 'pcb', 'weather' or 'ribbon'")
        return v

    @model_validator(mode="after")
    def _kind_specific(self) -> "InkSplitRequest":
        if self.kind == "pcb":
            if self.inks is not None:
                raise ValueError("pcb inks come from the render params; omit 'inks'.")
            if self.convert is not None:
                raise ValueError("convert is not used for the pcb kind.")
            return self
        if self.inks is None:
            raise ValueError(f"'inks' is required for the {self.kind} design.")
        if self.kind == "airport" and self.inks.layer_colors:
            raise ValueError("layer colors belong to the traffic design")
        if self.kind == "airport" and self.inks.weather_layer_colors:
            raise ValueError("weather layer inks belong to the weather design")
        if self.kind == "traffic" and self.inks.runway is not None:
            raise ValueError("runway ink belongs to the airport design")
        if self.kind == "traffic" and self.inks.weather_layer_colors:
            raise ValueError("weather layer inks belong to the weather design")
        if self.kind == "weather" and self.inks.runway is not None:
            raise ValueError("runway ink belongs to the airport design")
        if self.kind == "weather" and self.inks.layer_colors:
            raise ValueError("layer colors belong to the traffic design")
        if self.kind == "ribbon" and self.inks.runway is not None:
            raise ValueError("runway ink belongs to the airport design")
        if self.kind == "ribbon" and self.inks.layer_colors:
            raise ValueError("layer colors belong to the traffic design")
        if self.kind == "ribbon" and self.inks.weather_layer_colors:
            raise ValueError("weather layer inks belong to the weather design")
        if self.kind == "ribbon" and self.inks.pen == "pink":
            raise ValueError("the pink pen is not available for the ribbon design")
        return self


class InkFileOut(BaseModel):
    """One pen pass ready for the plotter."""

    model_config = ConfigDict(extra="forbid")

    ink: str
    hex: str
    layers: list[str]
    svg: str


class InkSplitResponse(BaseModel):
    """Plot files: one layered SVG for airport/traffic, else one per ink."""

    model_config = ConfigDict(extra="forbid")

    design_id: str
    kind: Kind
    cache_hit: bool
    files: list[InkFileOut]
    attribution: str
    warnings: list[str] = Field(default_factory=list)
