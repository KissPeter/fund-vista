"""Pydantic wire schemas for /v1. Pydantic is the single validation gate.

Conventions:
- Field ranges mirror the spec example (§2.3) with safe clamps so a slider
  can't send the pipeline into an infinite loop (e.g. hatch_pitch_mm > 0).
- ``extra="forbid"`` on params: a typo'd slider name fails loudly (422
  invalid_params) instead of being silently ignored.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    create_model,
    field_validator,
    model_validator,
)

from backend.penplot.config import (
    STL_MAX_FIT_MM,
    STL_MAX_MARGIN_MM,
    STL_MAX_SLICES,
    STL_MAX_STROKE_MM,
    STL_MIN_FIT_MM,
    STL_MIN_SLICES,
    STL_MIN_STROKE_MM,
    STL_VIEWS,
)

MethodName = Literal["contour", "centerline", "hatch", "flow"]
StlViewName = Literal["broad", "edge", "end"]
PageSizeName = Literal["A4", "A3", "A5", "Letter", "a4", "a3", "a5", "letter"]
Orientation = Literal["portrait", "landscape"]

# Display-only pen color (physical pen). Allowlist enforced by
# backgrounds.LINE_COLORS at render time; any value here must be a key there.
LineColorName = Literal["black", "white", "red", "blue", "green", "pink"]
# Display-only page background (paper texture preview). Vendored files in
# backend/penplot/backgrounds/ (white e-commerce frames pre-trimmed);
# "none" is plain paper. Independent of line_color - any combination works.
BackgroundName = Literal["none", "dark-texture", "light-texture"]


class PageParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    size: PageSizeName = "A4"
    orientation: Orientation = "portrait"
    margin_mm: float = Field(default=10.0, ge=10.0, le=30.0)
    padding_mm: float = Field(
        default=5.0, ge=0.0, le=20.0,
        description="Internal padding inside the margin/frame; artwork never touches the border.",
    )
    frame: bool = Field(
        default=False,
        description=(
            "Draw the whole-page margin frame (rounded border). Independent "
            "of the title-block band: a sheet can carry the frame, the band "
            "or both."
        ),
    )
    frame_radius_mm: float = Field(
        default=2.0, ge=0.0, le=20.0,
        description="Corner radius of the page frame; 0 is sharp.",
    )
    auto_orient: bool = Field(
        default=False,
        description=(
            "On a landscape page, emit a portrait sheet instead when the traced "
            "content is more than 1.2x taller than wide (same margin, scaled to "
            "fit). Wide content stays landscape."
        ),
    )


LabelAlign = Literal["left", "center", "right", "fill"]
#: Where the title sits: ``inside`` the border (band, default) or outside it,
#: ``below`` or ``above`` the page (frame gives up the strip, sheet stays A4).
LabelPlacement = Literal["inside", "below", "above"]
#: Wire cap per ``label.lines`` entry; matches the shop's page-title budget.
MAX_LABEL_LINE_CHARS = 52
LabelFont = Literal[
    "znikoslsvginot", "futural", "futuram", "simplex",
    "excalifont", "comic-shanns", "nunito",
]


class LabelParams(BaseModel):
    """Blueprint title-block label (bottom strip).

    Faces mirror Drawscape's hershey-text select (futural default, futuram,
    simplex, all single-stroke) plus three hybrid outline faces (excalifont,
    comic-shanns, nunito: TTF outlines traced to polylines, so the pen draws
    each stem twice). futural/futuram cover ASCII 33-126 incl. lowercase;
    simplex covers A-Z 0-9 space + 18 marks; outline faces cover Latin text
    incl. accents. Anything else is skipped with a
    `label_unsupported_characters` warning.

    ``border`` draws the title-block band around the lettering; the
    whole-page margin frame (:class:`PageParams`) is a separate, independent
    element, so a sheet can carry the frame, the band or both.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    text: str = Field(default="", max_length=120)
    align: LabelAlign = "right"
    height_mm: float = Field(default=5.0, gt=0.0, le=25.0)
    font: LabelFont = "znikoslsvginot"
    placement: LabelPlacement = Field(
        default="inside",
        description=(
            "inside: title band in the border (default). below/above: title "
            "and subtitle outside the border, no band; the page frame shrinks "
            "by the title strip on that side. The sheet stays A4."
        ),
    )
    lines: list[str] | None = Field(
        default=None,
        description=(
            f"Title, then optional subtitle (at most two lines, {MAX_LABEL_LINE_CHARS} "
            "characters each). When set it replaces ``text``; the subtitle is "
            "drawn smaller outside the border and after ' - ' inside it."
        ),
    )
    border: bool = Field(
        default=True,
        description=(
            "Draw the title-block band around the lettering: a closed rect "
            "spanning the full inner width from the top of the title strip "
            "down to the bottom margin - straight top edge landing square on "
            "the page-frame verticals, rounded bottom corners. The pads "
            "inset the lettering, not the band. Independent of the page frame."
        ),
    )
    border_radius_mm: float = Field(
        default=2.0, ge=0.0, le=20.0,
        description="Corner radius of the title-block frame; 0 is sharp.",
    )

    @field_validator("lines")
    @classmethod
    def _lines_ok(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return value
        if len(value) > 2:
            raise ValueError("at most two lines (title, subtitle)")
        for line in value:
            if len(line) > MAX_LABEL_LINE_CHARS:
                raise ValueError(
                    f"a label line is at most {MAX_LABEL_LINE_CHARS} characters"
                )
            if _CONTROL_CHARS.search(line):
                raise ValueError("control characters are not allowed in label lines")
        return value
    pad_left_mm: float = Field(
        default=0.0, ge=0.0, le=20.0,
        description="Text inset from the left frame vertical.",
    )
    pad_right_mm: float = Field(
        default=0.0, ge=0.0, le=20.0,
        description="Text inset from the right frame vertical.",
    )


# Measured machine feedrates (mm/min): pen-down drawing, pen-up travel.
# Deliberately NOT request parameters (2026-10-27) - the plot-time estimate
# (and the shop price derived from it + distance) stays comparable across
# converts and can't be inflated by clients. SPEC_V1.md PART Q.
DRAW_SPEED_MM_MIN: float = 2000.0
TRAVEL_SPEED_MM_MIN: float = 8000.0


class PenParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Only the servo pen-lift delay per stroke is tunable; the feedrates are
    # the machine constants above.
    pen_lift_s: float = Field(default=0.3, ge=0.0, le=10.0)


StatsTablePosition = Literal["top-left", "top-right", "bottom-left", "bottom-right"]


class StatsTableRow(BaseModel):
    """One plotted stats-table row: layer key + path count.

    Keys are the raw layer ids (``highways``); the renderer capitalizes
    the first letter for the drawn cell (``Highways``). Values are the
    ``path_counts`` integers from the citymap/airport import response -
    the frontend filters to non-zero layers before sending.
    """

    model_config = ConfigDict(extra="forbid")

    key: str = Field(min_length=1, max_length=32)
    value: int = Field(ge=0, le=999999)


class ContextTableRow(BaseModel):
    """One gallery context row: a catalogue spec label + its string value.

    Unlike :class:`StatsTableRow` the cells are free text (``Hajtás`` |
    ``Hidraulikus``), drawn verbatim. Lengths mirror the frontend contract
    (``MAX_CONTEXT_CELL`` = 64 chars).
    """

    model_config = ConfigDict(extra="forbid")

    label: str = Field(min_length=1, max_length=64)
    value: str = Field(max_length=64)


class ContextTableParams(BaseModel):
    """Gallery "add context to drawing" table, drawn in a page corner.

    Same geometry, insets and keep-out as :class:`StatsTableParams`; the
    row cap is the A4 legibility limit (12 rows). Off by default; empty rows
    are a silent no-op.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    position: StatsTablePosition = "top-right"
    rows: list[ContextTableRow] = Field(default_factory=list, max_length=12)
    pad_left_mm: float = Field(default=10.0, ge=0.0, le=20.0)
    pad_right_mm: float = Field(default=10.0, ge=0.0, le=20.0)
    pad_top_mm: float = Field(default=10.0, ge=0.0, le=20.0)
    pad_bottom_mm: float = Field(default=10.0, ge=0.0, le=20.0)


class StatsTableParams(BaseModel):
    """Layer-stats overlay table, drawn in a page corner (plotter strokes).

    Off by default; when enabled with a non-empty ``rows`` list the
    pipeline draws a bordered two-column table (key | value) anchored
    inside the page margins at ``position``. Empty rows are a silent
    no-op so the toggle can stay on before the first import lands.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    position: StatsTablePosition = "top-right"
    rows: list[StatsTableRow] = Field(default_factory=list, max_length=20)
    # Per-side insets (mm) from the inner margin rect - extra breathing
    # room between the table and the page edge/label strip, 0 keeps the
    # default 1 mm table gap.
    pad_left_mm: float = Field(default=0.0, ge=0.0, le=20.0)
    pad_right_mm: float = Field(default=0.0, ge=0.0, le=20.0)
    pad_top_mm: float = Field(default=0.0, ge=0.0, le=20.0)
    pad_bottom_mm: float = Field(default=0.0, ge=0.0, le=20.0)


class OcrTextParams(BaseModel):
    """Technical-drawing text: read printed labels (dimension numerals, slope
    marks) and re-draw them in the ZnikoSL single-stroke face instead of
    tracing the glyph outlines. Raster inputs only; needs the ``tesseract``
    binary (degrades to a warning when it is missing)."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    erase: bool = Field(
        default=False,
        description=(
            "Wipe the recognised labels from the drawing and do not re-draw "
            "them (e.g. a title or caption that should not be plotted)."
        ),
    )
    erase_color: bool = Field(
        default=False,
        description=(
            "Also wipe saturated-colour emblems (a national flag, a coloured "
            "logo) before tracing: compact, strongly coloured blobs in an "
            "otherwise grey drawing. Skipped when the picture is mostly colour."
        ),
    )
    min_chars: int = Field(
        default=3, ge=1, le=8,
        description=(
            "Shortest reading to accept. Real dimension labels are almost "
            "always 3+ characters; 1-2 character readings are usually clutter "
            "(a degree label like 7° is always accepted)."
        ),
    )
    min_conf: float = Field(
        default=20.0, ge=5.0, le=100.0,
        description=(
            "Minimum reading agreement (%) to replace a label. Weaker readings "
            "stay as traced lines, so a misread never overwrites the artwork."
        ),
    )


class SvgMetaParams(BaseModel):
    """Per-request descriptive metadata for the output SVG (``<title>``/``<desc>``).

    Ownership (creator, rights, licence) is deliberately NOT a request field:
    it is server configuration (``PENPLOT_SVG_*``) so it cannot be removed or
    replaced by a client.
    """

    model_config = ConfigDict(extra="forbid")

    title: str = Field(default="", max_length=200)
    description: str = Field(default="", max_length=500)


class ConvertParams(BaseModel):
    """Slider state. Defaults match the spec §2.3 example.

    Line generation is multi-select: ``methods`` lists every generator to run
    (in order - hatch shading first, contour outlines last is the classic
    combination). Outputs are concatenated before the shared optimize chain.
    The singular ``method`` is a deprecated alias kept for old clients: it
    maps to a one-element ``methods`` and is cleared afterwards so the
    canonical form (and the result cache key) is always ``methods``-only.
    """

    model_config = ConfigDict(extra="forbid")

    method: MethodName | None = Field(
        default=None,
        description="Deprecated alias for methods=[method].",
    )
    methods: list[MethodName] | None = Field(
        default=None, min_length=1,
        description="Generators to run, in order. Defaults to ['hatch'].",
    )
    threshold: int = Field(default=128, ge=0, le=255)
    blur_radius: float = Field(default=1.0, ge=0.0, le=10.0)
    contrast: float = Field(
        default=1.0, ge=0.0, le=4.0,
        description="Linear contrast stretch before thresholding; 1.0 is neutral.",
    )
    brightness: float = Field(
        default=0.0, ge=-255.0, le=255.0,
        description="Additive brightness offset after contrast; 0 is neutral.",
    )
    remove_background: bool = Field(
        default=False,
        description="Flatten uneven paper background before thresholding.",
    )
    strip_hatch_px: int = Field(
        default=0, ge=0, le=50,
        description=(
            "Erase ink strokes thinner than this many pixels (source "
            "resolution) via morphological opening on the ink mask, applied "
            "after thresholding and before line generation. Removes "
            "hatch/cross-hatch texture - decorative or baked into the "
            "source image's own shading - while leaving bolder strokes "
            "(outlines, solid fills) intact; unlike remove_background this "
            "is texture-width-based, not a background/foreground guess. "
            "0 disables."
        ),
    )
    hatch_pitch_mm: float = Field(default=1.2, gt=0.0, le=10.0)
    hatch_angle_deg: float = Field(
        default=45.0, ge=0.0, lt=180.0,
        description=(
            "Hatch line direction in degrees. The cross pass (see "
            "cross_hatch) runs at +90° to this angle."
        ),
    )
    cross_hatch: bool = Field(
        default=True,
        description=(
            "Hatch method only: run the +90° cross pass over the darkest "
            "areas for tone depth. False = the hatching runs in the "
            "hatch_angle_deg direction only (single-direction hatch). "
            "Ignored by contour/centerline/flow."
        ),
    )
    contour_simplify: float = Field(default=2.0, ge=0.0, le=20.0)
    centerline_prune_px: int = Field(
        default=4, ge=0, le=50,
        description=(
            "Centerline method only: drop skeleton branches shorter than this "
            "many pixels (source resolution) - thinning spurs from stroke "
            "edges and noise. 0 disables pruning. Ignored by other methods."
        ),
    )
    curve_smooth: int = Field(
        default=0, ge=0, le=3,
        description=(
            "Chaikin corner-cutting passes over the merged polylines (mm "
            "space), rounding faceted contour/centerline corners into smooth "
            "curves - the stand-in for potrace alphamax/opttolerance and "
            "vtracer spline mode. 0 disables (identity)."
        ),
    )
    thin_lines: bool = Field(
        default=False,
        description=(
            "Keep thin/pale lines (dimension lines, seat outlines): binarise at "
            "``threshold`` first and smooth the black/white mask by "
            "``blur_radius`` instead of blurring the greyscale, which lifts "
            "pale 1 px strokes over the threshold and drops them."
        ),
    )
    trace_upscale: int = Field(
        default=1, ge=1, le=3,
        description=(
            "Supersample the image N-fold before tracing so thinned curves "
            "(wheels, arcs) follow sub-pixel curvature. Clamped so the "
            "supersampled long side stays within the server's pixel cap."
        ),
    )
    runway_ink_group: bool = Field(
        default=False,
        description=(
            "Vector SVG inputs only (plain contour): keep the artwork of the "
            "airport draft's runway layer groups (runways, osm-runways, runway) "
            "in a second <g id=\"runway-ink\"> of the result, so a client can "
            "recolour the runway without guessing it back from geometry. The "
            "other ink stays in the first group; geometry and layout are "
            "unchanged. Ignored for other inputs and methods."
        ),
    )
    layer_groups: bool = Field(
        default=False,
        description=(
            "Vector SVG inputs only (plain contour): keep each of the "
            "artwork's renderer layer groups (``<g id=\"traffic-...\">``: "
            "arrivals, departures, holding, go_around, map layers) as its own "
            "``<g id=\"traffic-...\" inkscape:groupmode=\"layer\">`` of the "
            "result instead of merging everything into one group. Geometry "
            "and layout are unchanged; page furniture stays in the first "
            "group. The shop's 3D city view groups ``buildings`` and ``map`` are "
            "kept the same way. Ignored for other inputs and methods, and when "
            "runway_ink_group is set."
        ),
    )
    strip_frame: bool = Field(
        default=False,
        description=(
            "Detect a border drawn around the artwork (long lines near the "
            "edges, double borders included) and crop to the inside of it, so "
            "the page's own frame/label/radius controls are the only frame. "
            "Raster inputs only; no frame found -> page_frame_not_found."
        ),
    )
    circles: bool = Field(
        default=False,
        description=(
            "Detect wheels/hubs/round holes on the raster (Hough + ring "
            "support) and draw them as exact circles instead of a faceted "
            "trace. Raster inputs only."
        ),
    )
    solids: bool = Field(
        default=False,
        description=(
            "Trace the outline of solid-black areas (tyres, engine blocks, "
            "flags) instead of thinning them into one squiggly centreline. "
            "Raster inputs only."
        ),
    )
    ocr_text: OcrTextParams = Field(default_factory=OcrTextParams)
    svg_meta: SvgMetaParams = Field(default_factory=SvgMetaParams)
    linemerge_tolerance_mm: float = Field(default=0.5, ge=0.0, le=5.0)
    linesimplify_tolerance_mm: float = Field(default=0.1, ge=0.0, le=2.0)
    linesort: bool = True
    reloop_tolerance_mm: float = Field(default=0.05, ge=0.0, le=2.0)
    full_quality: bool = Field(
        default=False,
        description=(
            "Run the full travel-optimisation chain (linesort + reloop) for "
            "vector inputs. Those stages reorder strokes for pen-travel speed "
            "only and do not change the drawn geometry, so vector previews "
            "skip them by default; set true for the final plot. Ignored for "
            "raster inputs (their defaults already optimise travel)."
        ),
    )
    page: PageParams = Field(default_factory=PageParams)
    pen: PenParams = Field(default_factory=PenParams)
    label: LabelParams = Field(default_factory=LabelParams)
    stats_table: StatsTableParams = Field(default_factory=StatsTableParams)
    context_table: ContextTableParams = Field(default_factory=ContextTableParams)
    line_color: LineColorName = Field(
        default="black",
        description=(
            "Display pen color (black/white/red/blue/green). Preview + SVG stroke "
            "only; never affects geometry or stats. Independent of background."
        ),
    )
    background: BackgroundName = Field(
        default="none",
        description=(
            "Display page background (none/dark-texture/light-texture). "
            "Vendored texture, white shop frame pre-trimmed, stretched to the "
            "full page. Preview + SVG fill layer only; never affects geometry "
            "or stats. Independent of line_color."
        ),
    )

    @model_validator(mode="after")
    def _resolve_methods(self) -> ConvertParams:
        """Canonicalize to ``methods``-only (deduped, order-preserving)."""
        if self.methods is None:
            self.methods = [self.method] if self.method is not None else ["hatch"]
        elif self.method is not None:
            raise ValueError("Use either 'methods' or legacy 'method', not both.")
        seen: list[str] = []
        for m in self.methods:
            if m not in seen:
                seen.append(m)
        self.methods = seen  # type: ignore[assignment]
        self.method = None  # alias consumed; keeps model_dump (cache key) canonical
        return self


class ConvertRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Hex sha256 from GET /v1/images + POST /v1/images responses. Uppercase is
    # accepted (C.2.7) and normalized to lowercase by the router, so the
    # normalisation there is functional, not dead code.
    image_id: str = Field(min_length=64, max_length=64, pattern=r"^[0-9a-fA-F]{64}$")
    params: ConvertParams = Field(default_factory=ConvertParams)


class ImageMetaResponse(BaseModel):
    image_id: str
    format: str
    width: int
    height: int
    is_vector: bool
    warnings: list[str] = Field(default_factory=list)
    expires_at: datetime


class PointsStats(BaseModel):
    before: int
    after: int


class SegmentsStats(BaseModel):
    before: int
    after: int


class LayerStats(BaseModel):
    """One kept layer group of a convert (``layer_groups``): its own strokes
    and pen-down length, so a client can price or report each layer."""

    id: str
    strokes: int
    pen_down_mm: float


class ConvertStats(BaseModel):
    points: PointsStats
    segments: SegmentsStats
    strokes: int
    pen_down_mm: float
    pen_up_mm: float
    estimated_time_s: float
    #: Per kept layer group, in document order; ``None`` unless ``layer_groups``
    #: split the result (the totals above always cover every layer).
    layers: list[LayerStats] | None = None


class ConvertResponse(BaseModel):
    image_id: str
    svg_url: str
    # Equivalent vpype recipe (same stages/tolerances), NOT byte-reproducing -
    # see backend/penplot/SPEC_V1.md, "Implementation & divergence log".
    vpype_command: str
    stats: ConvertStats
    warnings: list[str] = Field(default_factory=list)


class ResultMetaResponse(BaseModel):
    """Stats of a stored convert result - the shop prices a design from these."""

    image_id: str | None = None
    stats: ConvertStats
    warnings: list[str] = Field(default_factory=list)


class StlImportResponse(BaseModel):
    """Metadata for a validated, content-addressed STL upload."""

    image_id: str
    format: str
    filename: str
    faces: int
    extents_mm: tuple[float, float, float]
    canonical_axes: tuple[int, int, int]
    warnings: list[str] = Field(default_factory=list)
    expires_at: datetime


class StlViewParams(BaseModel):
    """Rendering knobs for ``POST /v1/stl/views`` (all ranges are server caps)."""

    model_config = ConfigDict(extra="forbid")

    views: list[StlViewName] = Field(
        default_factory=lambda: ["broad", "edge", "end"],
        min_length=1, max_length=3,
        description="Views to render; the shop's custom-design tab uses all three.",
    )
    slices: int = Field(default=8, ge=STL_MIN_SLICES, le=STL_MAX_SLICES)
    fit_mm: float = Field(default=180.0, ge=STL_MIN_FIT_MM, le=STL_MAX_FIT_MM)
    margin_mm: float = Field(default=5.0, ge=0.0, le=STL_MAX_MARGIN_MM)
    stroke_mm: float = Field(default=0.2, ge=STL_MIN_STROKE_MM, le=STL_MAX_STROKE_MM)

    @field_validator("views")
    @classmethod
    def _canonical_views(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("views must not contain duplicates")
        # Response order and cache keys never depend on the client's order.
        return [view for view in STL_VIEWS if view in value]


class StlViewsRequest(BaseModel):
    """Body of ``POST /v1/stl/views``: a stored STL plus view parameters."""

    model_config = ConfigDict(extra="forbid")

    image_id: str = Field(min_length=64, max_length=64, pattern=r"^[0-9a-fA-F]{64}$")
    params: StlViewParams = Field(default_factory=StlViewParams)


class StlViewResult(BaseModel):
    """One artwork-only view: a stored SVG, its sidecar and server-computed stats."""

    view: StlViewName
    result_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    svg_url: str
    meta_url: str
    stats: ConvertStats


class StlViewsResponse(BaseModel):
    image_id: str
    generator_version: str
    views: list[StlViewResult]


class TokenRequest(BaseModel):
    """Mint a signed design token for a known image (shop bridge, §2)."""

    model_config = ConfigDict(extra="forbid")

    image_id: str = Field(min_length=64, max_length=64, pattern=r"^[0-9a-fA-F]{64}$")


class TokenResponse(BaseModel):
    # design_id reuses the content-addressed image_id (no new id scheme).
    design_id: str
    # Unix epoch seconds (now + token_ttl_hours).
    exp: int
    # hex(HMAC_SHA256(secret, design_id + "|" + exp)).
    sig: str


class TokenVerifyResponse(BaseModel):
    design_id: str
    exp: int
    valid: bool
    # ok | ok_previous_secret | bad_design_id | bad_expiry | expired |
    # bad_signature | signing_unconfigured.
    reason: str


class RetainResponse(BaseModel):
    """A purchased design promoted to the retained TTL (§4, option a)."""

    image_id: str
    retained: bool = True
    expires_at: datetime


class HealthResponse(BaseModel):
    status: str  # ok | degraded | down
    # reachable | unreachable | unconfigured (no Redis client configured).
    redis: str
    disk_free_mb: float
    store_writable: bool


# -- Gallery sheet compose (POST /v1/compose-sheet) ---------------------------
#
# The compose request reuses the convert models' field definitions (same names,
# ranges and defaults) so the two wire contracts cannot drift. The sheet is
# always A4 and the title lines travel as a top-level ``lines`` list, so the
# ``size`` field and the label's ``enabled``/``text`` fields are left out.

_COMPOSE_PAGE_FIELDS = {
    name: (info.annotation, info)
    for name, info in PageParams.model_fields.items()
    if name != "size"
}
_COMPOSE_LABEL_FIELDS = {
    name: (info.annotation, info)
    for name, info in LabelParams.model_fields.items()
    if name not in ("enabled", "text", "lines")
}

ComposePageParams = create_model(
    "ComposePageParams",
    __config__=ConfigDict(extra="forbid"),
    **_COMPOSE_PAGE_FIELDS,
)
ComposeLabelParams = create_model(
    "ComposeLabelParams",
    __config__=ConfigDict(extra="forbid"),
    **_COMPOSE_LABEL_FIELDS,
)


class ComposeLayout(BaseModel):
    model_config = ConfigDict(extra="forbid")

    page: ComposePageParams = Field(default_factory=ComposePageParams)  # type: ignore[valid-type]
    label: ComposeLabelParams = Field(default_factory=ComposeLabelParams)  # type: ignore[valid-type]


class ComposeContextPads(BaseModel):
    """Per-side insets of the context table (same ranges as ContextTableParams.pad_*)."""

    model_config = ConfigDict(extra="forbid")

    left: float = Field(default=10.0, ge=0.0, le=20.0)
    right: float = Field(default=10.0, ge=0.0, le=20.0)
    top: float = Field(default=10.0, ge=0.0, le=20.0)
    bottom: float = Field(default=10.0, ge=0.0, le=20.0)


_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


class ComposeContextTable(BaseModel):
    """Gallery context table; rows and row cap mirror ContextTableParams."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    position: StatsTablePosition = "top-right"
    rows: list[ContextTableRow] = Field(default_factory=list, max_length=12)
    pads: ComposeContextPads = Field(default_factory=ComposeContextPads)

    @model_validator(mode="after")
    def _no_control_chars(self) -> ComposeContextTable:
        for row in self.rows:
            if _CONTROL_CHARS.search(row.label) or _CONTROL_CHARS.search(row.value):
                raise ValueError("control characters are not allowed in context rows")
        return self


class ComposeSheetArtwork(BaseModel):
    """One stored STL view selected for a multi-panel sheet.

    ``result_id`` is the content-addressed id of a server-stored ``_stlview``
    result. The composer verifies it against the store: a caller cannot smuggle
    an arbitrary SVG through a made-up id.
    """

    model_config = ConfigDict(extra="forbid", strict=True)

    svg: str = Field(min_length=1)
    result_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    view: StlViewName | None = None


class ComposeSheetRequest(BaseModel):
    """Stateless gallery sheet: artwork SVG + layout + title lines + context table."""

    model_config = ConfigDict(extra="forbid")

    svg: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "Artwork SVG document, embedded unchanged. Exactly one of `svg` and "
            "a non-empty `artworks` list is required. Size-capped by "
            "max_upload_bytes."
        ),
    )
    artworks: list[ComposeSheetArtwork] | None = Field(
        default=None, max_length=3,
        description="Up to three stored STL views, combined into one sheet.",
    )
    store: bool = Field(
        default=False,
        description=(
            "Persist the composed inline SVG sheet as an orderable `_stlsheet` "
            "result. Requires `artwork='inline'` and `preview='svg'`."
        ),
    )
    ink_hex: str = Field(default="#1a1a1a", pattern=r"^#[0-9a-fA-F]{6}$")
    layout: ComposeLayout = Field(default_factory=ComposeLayout)
    lines: list[Annotated[str, StringConstraints(max_length=MAX_LABEL_LINE_CHARS)]] = Field(
        default_factory=list, max_length=2,
        description="Title then subtitle. Blank entries are dropped.",
    )
    context_table: ComposeContextTable = Field(default_factory=ComposeContextTable)
    artwork: Literal["image", "inline"] = Field(
        default="image",
        description=(
            "How the artwork is embedded. image: one base64 <image> (the preview). "
            "inline: the artwork's own vector markup in one transformed <g>, "
            "plottable; the sheet then carries no <image> and no <text>. Refused "
            "(422): script, style, animation, external or escaped url(), "
            "clip-path, mask, markers, and artwork that reaches past its box."
        ),
    )
    preview: Literal["svg", "png"] = Field(
        default="svg",
        description=(
            "Output format. svg: the composed sheet (default, unchanged). png: the "
            "same sheet rasterized at a server-fixed size (fitted in 3840 x 2160, aspect "
            "kept); the response is image/png with an X-Preview-Url header. The "
            "order file never uses png."
        ),
    )
    pen: str | None = Field(
        default=None, pattern=r"^#[0-9a-fA-F]{6}$",
        description=(
            "Pen colour. Baked into the artwork's solid paint and the sheet's "
            "furniture; absent keeps ink_hex for the furniture and the artwork's own paint."
        ),
    )
    paper: str | None = Field(
        default=None, pattern=r"^#[0-9a-fA-F]{6}$",
        description="Paper colour, the PNG canvas background (default #ffffff). Ignored by svg.",
    )
    runway: str | None = Field(
        default=None, pattern=r"^#[0-9a-fA-F]{6}$",
        description=(
            "Runway colour, baked into the artwork elements whose id contains "
            "'runway'. Absent: those elements take pen."
        ),
    )

    @model_validator(mode="after")
    def _one_artwork_source(self) -> ComposeSheetRequest:
        has_svg = self.svg is not None
        has_artworks = bool(self.artworks)
        if has_svg == has_artworks:
            raise ValueError("exactly one of svg or artworks is required")
        if self.store and not has_artworks:
            raise ValueError("store=true requires artworks")
        if self.store and (self.artwork != "inline" or self.preview != "svg"):
            raise ValueError("store=true requires artwork='inline' and preview='svg'")
        return self

    @model_validator(mode="after")
    def _no_control_chars(self) -> ComposeSheetRequest:
        if any(_CONTROL_CHARS.search(line) for line in self.lines):
            raise ValueError("control characters are not allowed in lines")
        return self
