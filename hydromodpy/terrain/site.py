"""The [site] section: where the catchment is and how its ground is prepared.

The domain is one of four exclusive ways (`choices`): `outlet = [x, y]` delineates the
watershed of the point, `bbox = [xmin, ymin, xmax, ymax]` cuts a rectangle from the DEM,
`polygon = "file"` reads a watershed file, `synthetic = {...}` builds the site from a
formula; none of them takes the whole DEM. The keys a way reads sit beside it
(`snap_window`, `snap_to`, `buffer` for an outlet, `buffer` for a polygon).

`buffer` is the margin around the catchment, in one of three forms: a length is a
distance ("2 km", a bare number in m), "150 %" is a share of the square root of the
catchment area in km2, and "20 % of area" is an area increase, solved on the real
polygon because the distance it gives depends on the shape, not only on the area.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BeforeValidator, Field, model_validator

from hydromodpy.options import FolderName, Options
from hydromodpy.terrain.bed import Bed
from hydromodpy.terrain.corrections import Crossings
from hydromodpy.terrain.dem import SyntheticDomain
from hydromodpy.terrain.streams import Streams
from hydromodpy.units import Length, read_si

PERCENT_FORM = re.compile(r"^\s*([0-9]*\.?[0-9]+)\s*%\s*$")
"""A percentage: "150 %"."""

AREA_PERCENT_FORM = re.compile(r"^\s*([0-9]*\.?[0-9]+)\s*%\s*of\s*area\s*$", re.I)
"""A percentage of the area: "20 % of area"."""

REFUSED_KEYS = {
    "enforce_streams": "the base model puts drains on every cell top, delete the key",
    "dam_carve": "the dam carve is removed, delete the key",
}


def as_buffer(value: float | str) -> float | str:
    """`buffer` in one of its three written forms, kept in the form that says which rule
    it selects: a float is a distance in m, "N %" a share of sqrt(area), "N % of area" an
    area increase."""
    if isinstance(value, str):
        token = value.strip()
        if not token:
            raise ValueError('site.buffer cannot be empty, write "150 %" or "2 km"')
        area_form = AREA_PERCENT_FORM.match(token)
        if area_form:
            percent = float(area_form.group(1))
            if percent <= 0.0:
                raise ValueError('site.buffer percent must be > 0, or write a length like "2 km"')
            return f"{percent!r}".removesuffix(".0") + " % of area"
        percent_form = PERCENT_FORM.match(token)
        if percent_form:
            percent = float(percent_form.group(1))
            if percent <= 0.0:
                raise ValueError('site.buffer percent must be > 0, or write a length like "2 km"')
            return f"{percent!r}".removesuffix(".0") + " %"
        metres = read_si(token, "length")
        if metres <= 0.0:
            raise ValueError("site.buffer distance must be > 0")
        return metres
    metres = float(value)
    if metres <= 0.0:
        raise ValueError("site.buffer distance must be > 0")
    return metres


Buffer = Annotated[float | str, BeforeValidator(as_buffer)]
"""The `buffer` field: a length in m, or a percentage text."""


class Breach(Options):
    """[site.breach] the limits of the capped breach, read with conditioning = "capped_breach"."""

    max_depth: Length = Field(
        0.5,
        gt=0,
        description="Largest cumulative lowering of one breach path, in m, a sum over the "
        "cells of a path. A costlier depression is filled.",
    )
    max_distance: Length = Field(
        200.0,
        gt=0,
        description="Longest breach path in m, counted as ceil(max_distance / cell) cells.",
    )


class Lakes(Options):
    """[site.lakes] lake polygons the ground corrections leave alone, read from
    [data.lake_geometry] when no `path` is given."""

    path: Path | None = Field(
        None, description="Lake polygons file, read whole when given, else [data.lake_geometry]."
    )


def missing_streams_refusal(streams: Streams | None, needed_by: str) -> str | None:
    """Why `needed_by` needs a stream network that `streams` does not give, or None."""
    if streams is not None:
        return None
    return (
        f"{needed_by} needs the river network drawn from the DEM, and [site] has no "
        'streams table. Add one with its threshold, for example site.streams = { threshold = "0.5 km2" }'
    )


class SiteOptions(Options):
    """[site] the catchment of the model and how its ground is prepared."""

    choices = (
        {
            "outlet": ("snap_window", "snap_to", "buffer"),
            "bbox": (),
            "polygon": ("buffer",),
            "synthetic": (),
        },
    )

    name: FolderName | None = Field(None, description="Name of the catchment.")
    gauge: str | None = Field(
        None,
        description="Station that measures the discharge at the outlet. Compared with "
        "[data.discharge] and with the published catchment area.",
    )
    crs: str | None = Field(
        None,
        description="Projected CRS of the site, required only when the DEM has none or for a "
        "synthetic site. Must match the DEM CRS when both are set.",
    )
    resolution: Length | None = Field(
        None,
        gt=0,
        description="Cell size the DEM is aggregated to first, in m. Unset keeps the pixel.",
    )
    conditioning: Literal["fill", "breach", "capped_breach"] = Field(
        "fill",
        description="How the DEM is conditioned: 'fill' raises each closed depression to "
        "its spill level, 'breach' carves through its barrier, 'capped_breach' breaches "
        "within the limits of `breach` and fills the rest.",
    )
    breach: Breach | None = Field(
        None, description="Limits of 'capped_breach'. Unset keeps their defaults."
    )
    extent: Literal["box", "buffered_catchment", "catchment"] = Field(
        "box",
        description="DEM surface the domain uses: the buffered rectangle, the buffered "
        "catchment, or the catchment only.",
    )
    terrain_engine: str = Field(
        "whitebox_workflows", description="Terrain engine, a key of TERRAIN_ENGINES."
    )
    outlet: tuple[float, float] | None = Field(
        None, description="Outlet [x, y] in m: the watershed of the point, snapped in its window."
    )
    snap_window: Length | None = Field(
        None,
        gt=0,
        description="Full side of the square the outlet moves in, in m, reaching "
        "floor(snap_window / (2 * cell)) cells on each side.",
    )
    snap_to: Literal["largest_accumulation", "nearest_stream"] = Field(
        "largest_accumulation",
        description="Where the outlet lands in its window: the cell of largest accumulation, "
        "or the nearest stream cell, which needs site.streams.",
    )
    buffer: Buffer | None = Field(
        None,
        description='Margin around the catchment: "150 %" a share of sqrt(area) in km2, '
        '"20 % of area" an area increase, "2 km" a distance.',
    )
    bbox: tuple[float, float, float, float] | None = Field(
        None, description="Rectangle [xmin, ymin, xmax, ymax] cut from the DEM, in m."
    )
    polygon: Path | None = Field(None, description="Watershed polygon file.")
    synthetic: SyntheticDomain | None = Field(
        None, description="A synthetic site built from a formula, with no DEM read."
    )
    streams: Streams | None = Field(
        None, description="The river network drawn from the DEM by flow accumulation."
    )
    lakes: bool | Lakes = Field(
        False,
        description="Read the lake polygons of [data.lake_geometry] (or of `path`) as lakes "
        "the ground corrections leave alone.",
    )
    crossings: Crossings | None = Field(
        None, description="Notch the ground at the crossings of the channel tree."
    )
    bed: Bed | None = Field(
        None, description="Fit the channel bed of the model top so it never rises downstream."
    )

    @model_validator(mode="before")
    @classmethod
    def _refuse_removed_keys(cls, data: Any) -> Any:
        if isinstance(data, dict):
            for key, advice in REFUSED_KEYS.items():
                if key in data:
                    raise ValueError(f"{key!r} is not accepted any more: {advice}")
        return data

    @model_validator(mode="after")
    def _check_the_domain(self) -> SiteOptions:
        if self.bbox is not None:
            xmin, ymin, xmax, ymax = self.bbox
            if not (xmin < xmax and ymin < ymax):
                raise ValueError(
                    "site.bbox needs xmin < xmax and ymin < ymax, "
                    f"got [{xmin:g}, {ymin:g}, {xmax:g}, {ymax:g}]"
                )
        if self.outlet is not None:
            if self.snap_window is None:
                raise ValueError(
                    "site.outlet needs site.snap_window, the side of the square the outlet "
                    'moves in, for example snap_window = "300 m"'
                )
            if self.buffer is None:
                raise ValueError(
                    'site.outlet needs site.buffer, for example buffer = "150 %" or buffer = "2 km"'
                )
            if self.snap_to == "nearest_stream" and self.streams is None:
                refusal = missing_streams_refusal(self.streams, "site.snap_to = 'nearest_stream'")
                raise ValueError(refusal)
        if self.polygon is not None and self.buffer is None:
            raise ValueError(
                'site.polygon needs site.buffer, for example buffer = "150 %" or buffer = "2 km"'
            )
        return self

    @model_validator(mode="after")
    def _check_the_corrections(self) -> SiteOptions:
        """The notch and the bed fit follow the channel tree of a delineated catchment."""
        if self.breach is not None and self.conditioning != "capped_breach":
            raise ValueError(
                'site.breach is read with conditioning = "capped_breach" only: write that '
                "conditioning, or delete the breach table"
            )
        if self.lakes and self.crossings is None and self.bed is None:
            raise ValueError(
                "site.lakes is read by site.crossings and site.bed only: add one of them, "
                "or delete lakes"
            )
        for key, options in (("crossings", self.crossings), ("bed", self.bed)):
            if options is None:
                continue
            refusal = missing_streams_refusal(self.streams, f"site.{key}")
            if refusal is not None:
                raise ValueError(refusal)
            if self.outlet is None and self.polygon is None:
                raise ValueError(
                    f"site.{key} fits a delineated catchment: it needs site.outlet or "
                    "site.polygon, not bbox, synthetic or the whole DEM"
                )
        if self.streams is not None and self.synthetic is not None:
            raise ValueError(
                "site.streams draws the network from a DEM, and site.synthetic builds the "
                "site without one: keep one of the two"
            )
        return self

    @property
    def breach_limits(self) -> Breach | None:
        """The limits of the capped breach, None for another conditioning."""
        if self.conditioning != "capped_breach":
            return None
        return self.breach or Breach()
