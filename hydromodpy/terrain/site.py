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

from pydantic import BeforeValidator, model_validator

from hydromodpy.options import (
    FolderName,
    Numbers,
    Options,
    dev,
    expert,
    needs,
    needs_one,
    rises,
    user,
)
from hydromodpy.terrain.bed import Bed
from hydromodpy.terrain.corrections import Crossings
from hydromodpy.terrain.dem import SyntheticDomain
from hydromodpy.terrain.routing import DescentNumbers
from hydromodpy.terrain.streams import Streams
from hydromodpy.units import Length, read_si

# %% constants
PERCENT_FORM = re.compile(r"^\s*([0-9]*\.?[0-9]+)\s*%\s*$")
"""A percentage: "150 %"."""

AREA_PERCENT_FORM = re.compile(r"^\s*([0-9]*\.?[0-9]+)\s*%\s*of\s*area\s*$", re.I)
"""A percentage of the area: "20 % of area"."""

REFUSED_KEYS = {
    "enforce_streams": "the base model puts drains on every cell top, delete the key",
    "dam_carve": "the dam carve is removed, delete the key",
}


# %% the buffer
def as_buffer(value: float | str) -> float | str:
    """Normalise `buffer` to one of its three written forms.

    The form says which rule it selects: a float is a distance in m, "N %" a share of sqrt(area), "N
    % of area" an area increase.

    Parameters
    ----------
    value : float | str
        Distance in m, or text with a length unit or a percentage, from `[site]` buffer.

    Returns
    -------
    float | str
        Distance in m, or the percentage text.

    Raises
    ------
    ValueError
        When the text is empty or the distance or percentage is not positive.
    """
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


# %% the numbers of the site
class Breach(Options):
    """[site.breach] the limits of the capped breach, read with conditioning = "capped_breach"."""

    max_depth: Length = expert(
        0.5,
        gt=0,
        description="Largest total lowering of one breach path, summed over its cells. A "
        "depression that needs more is filled.",
    )
    max_distance: Length = expert(
        200.0,
        gt=0,
        description="Longest breach path, counted as ceil(max_distance / cell) cells.",
    )
    report_threshold: Length = dev(
        0.01,
        ge=0,
        description="The breach report counts a cell as lowered or raised only when it moved "
        "by more than this.",
    )


class Lakes(Options):
    """[site.lakes] lake polygons the ground corrections leave alone, read from
    [data.lake_geometry] when no `path` is given."""

    path: Path | None = user(
        None,
        unset="from [data.lake_geometry]",
        description="File of the lake polygons, read whole.",
        examples=["data/lakes.gpkg"],
    )


class DemLimits(Numbers):
    """[site.dem_limits] what a DEM must be for the routing to read it."""

    ties = (
        rises("finest_cell", "coarsest_cell", equal=True),
        rises("lowest_elevation", "highest_elevation"),
    )

    finest_cell: Length = expert(1.0, gt=0, description="Smallest cell size the routing takes.")
    coarsest_cell: Length = expert(250.0, gt=0, description="Largest cell size the routing takes.")
    lowest_elevation: Length = expert(
        -500.0, description="A DEM that goes below this is refused, often an undeclared nodata."
    )
    highest_elevation: Length = expert(9000.0, description="A DEM that goes above this is refused.")
    square_tolerance: float = dev(
        0.01,
        ge=0,
        unit="-",
        description="Pixels are square when their two sides differ by less than this share of "
        "the longer one.",
    )
    edge_sill: Length = expert(
        5.0,
        ge=0,
        description="A warning is written when a stream leaves the DEM behind a divide lower than "
        "this, because it may in fact flow into the catchment. 0 warns less, a larger height more.",
    )
    same_cell_tolerance: float = dev(
        1.0e-6,
        ge=0,
        unit="-",
        description="site.resolution is the pixel of the DEM, and nothing is resampled, when "
        "they differ by less than this share of the pixel.",
    )


class DemWindow(Numbers):
    """[site.dem_window] how much ground beyond the declared domain is taken."""

    margin: Length = expert(
        500.0,
        ge=0,
        description="Ground kept around the box of a polygon or bbox when the DEM is "
        "downloaded, and around a polygon when it is cut.",
    )
    outlet_reach: Length = expert(
        30_000.0,
        gt=0,
        description="Half side of the square of DEM asked around an outlet, before the "
        "catchment is known. Make it larger than the length of the catchment.",
    )


class BufferNumbers(Numbers):
    """[site.buffer_outline] how the buffer around the catchment is drawn and solved."""

    circle_segments: int = dev(
        16,
        ge=1,
        unit="segments",
        description="Straight segments that draw a quarter circle of the buffer outline.",
    )
    distance_tolerance: Length = dev(
        0.01,
        gt=0,
        description='Precision of the distance solved for a buffer written "N % of area".',
    )
    search_steps: int = dev(
        10,
        ge=1,
        unit="steps",
        description='Times the search interval of "N % of area" is widened before giving up.',
    )
    search_growth: float = dev(
        1.01,
        gt=1.0,
        unit="-",
        description="Factor that widens the search interval at each of these steps.",
    )


# %% the [site] section
def missing_streams_refusal(streams: Streams | None, needed_by: str) -> str | None:
    """Why `needed_by` needs a stream network that `streams` does not give, or None.

    Parameters
    ----------
    streams : Streams | None
        River network settings, from `[site.streams]`, None when absent.
    needed_by : str
        What needs the network, named in the sentence.

    Returns
    -------
    str | None
        Refusal sentence, or None when `streams` is given.
    """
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
    ties = (
        needs(
            "outlet",
            "snap_window",
            "buffer",
            why='for example snap_window = "300 m" and buffer = "150 %"',
        ),
        needs("polygon", "buffer", why='for example buffer = "150 %" or buffer = "2 km"'),
        needs("breach", ("conditioning", "capped_breach"), why="the only one that reads it"),
        needs_one("lakes", "crossings", "bed", why="only they read the lakes"),
        needs(
            "crossings",
            "streams",
            why="it follows the river network drawn from the DEM, for example "
            'streams = { threshold = "0.5 km2" }',
        ),
        needs(
            "bed",
            "streams",
            why="it follows the river network drawn from the DEM, for example "
            'streams = { threshold = "0.5 km2" }',
        ),
        needs_one("crossings", "outlet", "polygon", why="it fits a delineated catchment"),
        needs_one("bed", "outlet", "polygon", why="it fits a delineated catchment"),
    )

    name: FolderName | None = user(
        None,
        unset="no name",
        description="Name of the catchment, kept with the run.",
        examples=["nancon"],
    )
    gauge: str | None = user(
        None,
        unset="no gauge",
        description="Station that measures the discharge at the outlet. Compared with "
        "[data.discharge] and with the published catchment area.",
        examples=["J0014010"],
    )
    crs: str | None = user(
        None,
        unset="the one of the DEM",
        description="Projected coordinate system of the site. Required when the DEM has none. "
        "It must match the DEM's when both are set.",
        examples=["EPSG:2154"],
    )
    resolution: Length | None = user(
        None,
        gt=0,
        unset="the pixel of the DEM",
        description="Cell size the DEM is averaged to before routing. A larger cell runs "
        "faster and smooths the valleys.",
        examples=["75 m"],
    )
    conditioning: Literal["fill", "breach", "capped_breach"] = expert(
        "fill",
        description="How closed depressions of the DEM are removed: 'fill' raises each to its "
        "spill level, 'breach' carves through its barrier, 'capped_breach' carves within the "
        "limits of `breach` and fills the rest.",
    )
    breach: Breach | None = expert(
        None,
        unset="the defaults of each key",
        description="Limits of the breach when conditioning is 'capped_breach'.",
    )
    extent: Literal["box", "buffered_catchment", "catchment"] = expert(
        "box",
        description="DEM surface the model covers: the buffered rectangle, the buffered "
        "catchment, or the catchment only.",
    )
    terrain_engine: str = expert(
        "numpy_d8",
        description="Code that conditions the DEM, routes the water and delineates: "
        "'numpy_d8', or an engine a plugin adds.",
    )
    outlet: tuple[float, float] | None = user(
        None,
        unit="m",
        unset="no outlet",
        description="Outlet [x, y]. The model covers the catchment of this point, moved onto "
        "the river inside its snap window.",
        examples=[[389_500.0, 6_816_200.0]],
    )
    snap_window: Length | None = user(
        None,
        gt=0,
        unset="required with outlet",
        description="Full side of the square the outlet may move in. It reaches "
        "floor(snap_window / (2 * cell)) cells on each side.",
        examples=["300 m"],
    )
    snap_to: Literal["largest_accumulation", "nearest_stream"] = expert(
        "largest_accumulation",
        description="Where the outlet lands in its window: the cell that drains the most, or "
        "the nearest cell of site.streams.",
    )
    buffer: Buffer | None = user(
        None,
        unset="required with outlet or polygon",
        description='Margin of model around the catchment: "150 %" of the square root of its '
        'area in km2, "20 % of area" an area increase, "2 km" a distance.',
        examples=["150 %", "2 km"],
    )
    bbox: tuple[float, float, float, float] | None = user(
        None,
        unit="m",
        unset="no rectangle",
        description="Rectangle [xmin, ymin, xmax, ymax] cut from the DEM. It is enough without a DEM "
        "to load the data that lie in it, in the mode `prepare` up to `data`.",
        examples=[[385_000.0, 6_810_000.0, 395_000.0, 6_820_000.0]],
    )
    polygon: Path | None = user(
        None,
        unset="no file",
        description="File of the catchment polygon, used in place of an outlet.",
        examples=["data/catchment.gpkg"],
    )
    synthetic: SyntheticDomain | None = user(
        None,
        unset="a real site",
        description="A synthetic site built from a formula, with no DEM read.",
    )
    streams: Streams | None = user(
        None,
        unset="no network",
        description="The river network drawn from the DEM by flow accumulation.",
        examples=[{"threshold": "0.5 km2"}],
    )
    lakes: bool | Lakes = user(
        False,
        description="Read the lake polygons of [data.lake_geometry], or of `path`, as lakes "
        "the ground corrections leave alone.",
    )
    crossings: Crossings | None = expert(
        None,
        unset="no notch",
        description="Notch the ground where a road or a railway crosses a river.",
        examples=[{}],
    )
    bed: Bed | None = expert(
        None,
        unset="no fit",
        description="Fit the river bed of the model top so it never rises downstream.",
        examples=[{}],
    )
    descent: DescentNumbers = expert(
        DescentNumbers(),
        description="How water is followed down the ground of the mesh.",
    )
    dem_limits: DemLimits = expert(
        DemLimits(), description="What a DEM must be for the routing to read it."
    )
    dem_window: DemWindow = expert(
        DemWindow(), description="How much ground beyond the declared domain is taken."
    )
    buffer_outline: BufferNumbers = dev(
        BufferNumbers(), description="How the buffer around the catchment is drawn."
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
    def _rectangle_has_a_size(self) -> SiteOptions:
        """A bbox needs xmin < xmax and ymin < ymax"""
        if self.bbox is not None:
            xmin, ymin, xmax, ymax = self.bbox
            if not (xmin < xmax and ymin < ymax):
                raise ValueError(
                    "site.bbox needs xmin < xmax and ymin < ymax, "
                    f"got [{xmin:g}, {ymin:g}, {xmax:g}, {ymax:g}]"
                )
        return self

    @model_validator(mode="after")
    def _nearest_stream_has_a_network(self) -> SiteOptions:
        """An outlet with snap_to = "nearest_stream" needs the streams table"""
        if self.outlet is not None and self.snap_to == "nearest_stream" and self.streams is None:
            refusal = missing_streams_refusal(self.streams, "site.snap_to = 'nearest_stream'")
            raise ValueError(refusal)
        return self

    @model_validator(mode="after")
    def _network_has_a_dem(self) -> SiteOptions:
        """The streams are drawn from a DEM, so a synthetic site has none"""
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
