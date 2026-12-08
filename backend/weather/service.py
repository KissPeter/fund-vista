"""Weather render service: validation, the L4 render cache, field loads and the
plot-length cap. The HTTP layer (:mod:`backend.weather.router`) only maps
:class:`WeatherError` to the shared error body.

Cache: the composed SVG with its stats and warnings is one JSON value under
``weather_cache_key("render", token)``, where ``token`` is the sha1 of every
render parameter and the renderer version. The same token is the ``svg_url``
suffix, so ``GET /v1/weather/results/{token}`` reads the same entry.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import json
import logging
import re
from dataclasses import dataclass

from backend.weather import availability as _avail
from backend.weather.cache import cache_get, cache_set, weather_cache_key
from backend.weather.config import (
    attribution,
    bbox_region,
    CITIES,
    LAYER_FIELDS,
    LAYER_IDS,
    MAX_PLOT_LENGTH_M,
    REGIONS,
    Region,
)
from backend.weather.fields import FieldReader, load_subset
from backend.weather.geography import Geography, load_geography
from backend.weather.render import compose_artwork

log = logging.getLogger(__name__)

#: Bump when the composed SVG changes meaning, so cached renders expire.
RENDER_VERSION = "r3"

_TOKEN_RE = re.compile(r"^[0-9a-f]{40}$")


class WeatherError(Exception):
    """A request the service refuses; ``status`` and ``code`` go to the client."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


@dataclass(frozen=True)
class RenderSpec:
    """A validated render request with canonical (sorted, de-duplicated) lists."""

    date: dt.date
    time: int
    region: str
    orientation: str
    layers: tuple[str, ...]
    cities: tuple[str, ...]
    bbox: tuple[float, float, float, float] | None = None

    @classmethod
    def build(cls, *, date: str, time: int, region: str, orientation: str,
              layers: list[str], cities: list[str],
              bbox: tuple[float, float, float, float] | None = None) -> "RenderSpec":
        return cls(
            date=dt.date.fromisoformat(date),
            time=time,
            region=bbox_region(*bbox).name if bbox is not None else region,
            orientation=orientation,
            layers=tuple(name for name in LAYER_IDS if name in set(layers)),
            cities=tuple(name for name in CITIES if name in set(cities)),
            bbox=bbox,
        )

    def area(self) -> Region:
        """The drawn area: the explicit bbox when given, else the region preset."""
        if self.bbox is not None:
            return bbox_region(*self.bbox)
        return REGIONS[self.region]

    def fields(self) -> frozenset[str]:
        needed: set[str] = set()
        for layer in self.layers:
            needed |= LAYER_FIELDS[layer]
        return frozenset(needed)

    def token(self) -> str:
        """sha1 of every parameter that changes the artwork (plus the renderer version).

        The area is hashed both by region name and by the raw bbox, so two
        different boxes never share a cache entry. The credit is not part of the
        artwork (it is returned, not plotted), so its year is not hashed either.
        """
        payload = {
            "v": RENDER_VERSION,
            "date": self.date.isoformat(),
            "time": self.time,
            "region": self.region,
            "bbox": list(self.bbox) if self.bbox is not None else None,
            "orientation": self.orientation,
            "layers": list(self.layers),
            "cities": list(self.cities),
        }
        blob = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha1(blob.encode("utf-8")).hexdigest()


def _cache_key(token: str) -> str:
    return weather_cache_key("render", token)


async def render(spec: RenderSpec, *, reader: FieldReader | None = None,
                 geo: Geography | None = None, year: int | None = None) -> dict:
    """Return ``{"svg", "stats", "warnings", "attribution", "token", "cache_hit"}``.

    Raises :class:`WeatherError` for an out-of-window date (422 ``out_of_range``),
    a failed field read (502 ``weather_source_unavailable``) and a plot longer
    than :data:`MAX_PLOT_LENGTH_M` (422 ``weather_too_long``, never cached).
    """
    if year is None:
        year = dt.datetime.now(dt.timezone.utc).year
    credit = attribution(year)
    token = spec.token()
    cached = await cache_get(_cache_key(token))
    if cached is not None:
        try:
            doc = json.loads(cached)
            return {**doc, "token": token, "cache_hit": True}
        except ValueError:
            pass  # unreadable entry: rebuild it below

    avail = _avail.check(spec.date, spec.time)
    if avail["status"] != "available":
        near = avail["nearest"]
        raise WeatherError(
            422, "out_of_range",
            f"Date {spec.date.isoformat()} {spec.time:02d}:00 UTC is outside the available window; "
            f"nearest is {near['date']} {near['time']:02d}:00 UTC.",
        )

    region = spec.area()
    when = dt.datetime.combine(spec.date, dt.time(spec.time))
    needed = spec.fields()
    fields: dict = {}
    grid = None
    if needed:
        try:
            sub = await load_subset(when, region, reader, needed)
        except ValueError as exc:
            raise WeatherError(422, "out_of_range", str(exc)) from exc
        except Exception as exc:
            # The raw error can name bucket paths: log it here, answer generically.
            log.warning("weather field read failed (%s): %s", spec.date.isoformat(), exc)
            raise WeatherError(502, "weather_source_unavailable",
                               "Weather field source is unavailable; retry later.") from exc
        fields = {name: sub.field(name) for name in needed}
        grid = (sub.lat, sub.lon)

    base = geo if geo is not None else load_geography()
    artwork = await asyncio.to_thread(
        compose_artwork,
        region=region, orientation=spec.orientation, layers=spec.layers,
        cities=spec.cities, geo=base.clipped(region), grid=grid, fields=fields,
    )
    warnings = list(artwork.warnings)
    if spec.bbox is not None and spec.bbox != (region.lat0, region.lon0, region.lat1, region.lon1):
        warnings.append("bbox_snapped")
    total = artwork.stats["total"]
    length_m = total["mm"] / 1000.0
    if length_m > MAX_PLOT_LENGTH_M:
        raise WeatherError(
            422, "weather_too_long",
            f"This map would plot {length_m:.1f} m of line ({total['minutes']:.1f} min); "
            f"the limit is {MAX_PLOT_LENGTH_M:.0f} m. Turn off a layer (isobars, Z500 or "
            "isotherms) or use fewer cities.",
        )
    doc = {
        "svg": artwork.svg,
        "stats": artwork.stats,
        "warnings": sorted(set(warnings)),
        "attribution": credit,
    }
    await cache_set(_cache_key(token), json.dumps(doc, separators=(",", ":")))
    return {**doc, "token": token, "cache_hit": False}


async def load_result_svg(token: str) -> str | None:
    """The cached SVG for a render token, or None when unknown or expired."""
    if not _TOKEN_RE.match(token):
        return None
    cached = await cache_get(_cache_key(token))
    if cached is None:
        return None
    try:
        return json.loads(cached)["svg"]
    except (ValueError, KeyError):
        return None
