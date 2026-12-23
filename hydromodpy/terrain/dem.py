"""The digital elevation model of a site, read from a raster or built from a formula.

Elevations in m on a north-up grid, row 0 at the north, the affine transform in
rasterio order (a, b, c, d, e, f). A synthetic site is a rectangle whose
elevation is an analytical form: a flat plane, a plane rising to the west, or a
circular island above a sea floor.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Literal

import numpy as np
from pydantic import Field, PositiveInt, model_validator

from hydromodpy.options import Options, user
from hydromodpy.units import Length

DEM_NODATA = -9999.0
"""No-data value of a DEM raster that declares none, in m."""


SYNTHETIC_CRS = "EPSG:2154"
"""CRS of a synthetic site when [site] gives none."""

SHAPE_KEYS = {
    "flat": frozenset({"base_elevation"}),
    "linear": frozenset({"base_elevation", "right_to_left_amplitude"}),
    "radial_island": frozenset(
        {"base_elevation", "island_radius", "crest_elevation", "center_x", "center_y"}
    ),
}
"""The height keys each shape of a synthetic site reads."""


Side = Annotated[Length, Field(gt=0)]
"""A side of the domain, m."""


class SyntheticDomain(Options):
    """[site.synthetic] a rectangle whose elevation is an analytical shape.

    `shape` picks the law; the heights of the shape sit beside it, and a height the shape
    does not read is refused by name.
    """

    size: tuple[Side, Side] = user(
        (100.0, 1.0),
        description="Length of the domain from west to east and from south to north, "
        "[length_x, length_y].",
        examples=[["1 km", "500 m"]],
    )
    cells: tuple[PositiveInt, PositiveInt] = user(
        (100, 1),
        description="Number of cells along x and along y, [nx, ny]. ny = 1 makes a cross-section.",
    )
    corner: tuple[float, float] = user(
        (0.0, 0.0), unit="m", description="Coordinates [xmin, ymin] of the south-west corner."
    )
    shape: Literal["flat", "linear", "radial_island"] = user(
        "flat",
        description="The law of the elevation: 'flat' ground, a 'linear' plane, or the dome of "
        "a 'radial_island' above a sea floor.",
    )
    base_elevation: float | None = user(
        None,
        unit="m",
        unset="20 m, or -1 m for an island",
        description="Elevation of the flat ground, of the east edge of the plane, or of the sea "
        "floor around the island.",
        examples=[20.0],
    )
    right_to_left_amplitude: float = user(
        0.0,
        unit="m",
        description="Rise from the east edge to the west edge, shape 'linear' only.",
    )
    island_radius: Length | None = user(
        None,
        gt=0,
        unset="35 % of the smallest side",
        description="Distance of the shore from the island centre, shape 'radial_island' only.",
        examples=["350 m"],
    )
    crest_elevation: float = user(
        10.0,
        unit="m",
        description="Elevation at the island centre, shape 'radial_island' only.",
    )
    center_x: Length | None = user(
        None,
        unset="the grid middle",
        description="x of the island centre, shape 'radial_island' only.",
        examples=[500.0],
    )
    center_y: Length | None = user(
        None,
        unset="the grid middle",
        description="y of the island centre, shape 'radial_island' only.",
        examples=[500.0],
    )

    @model_validator(mode="after")
    def _square_cells(self) -> SyntheticDomain:
        """A synthetic site needs square cells, so size[0] / cells[0] equals size[1] / cells[1]."""
        if abs(self.size[0] / self.cells[0] - self.size[1] / self.cells[1]) > 1e-12:
            raise ValueError(
                "a synthetic site needs square cells, so size[0] / cells[0] must equal "
                "size[1] / cells[1]. Change cells"
            )
        return self

    @model_validator(mode="after")
    def _keys_of_the_shape(self) -> SyntheticDomain:
        """Refuse a height the shape does not read, and the island bounds."""
        written = self.model_fields_set - {"size", "cells", "corner", "shape"}
        unknown = sorted(written - SHAPE_KEYS[self.shape])
        if unknown:
            raise ValueError(
                f"site.synthetic.{unknown[0]} is read by another shape than {self.shape!r}, delete it"
            )
        if self.base_elevation is None:
            self.__dict__["base_elevation"] = -1.0 if self.shape == "radial_island" else 20.0
        if self.shape == "radial_island":
            if not self.base_elevation < 0.0:
                raise ValueError(
                    "site.synthetic.base_elevation must be < 0 for shape 'radial_island', "
                    "so the sea floor stays submerged"
                )
            if not self.crest_elevation > 0.0:
                raise ValueError(
                    "site.synthetic.crest_elevation must be > 0 for shape 'radial_island'"
                )
            if not self.crest_elevation > self.base_elevation:
                raise ValueError(
                    "site.synthetic.crest_elevation must be above base_elevation for shape 'radial_island'"
                )
        return self


@dataclass(frozen=True)
class Raster:
    """One band of a raster in memory: values, affine transform, CRS, no-data, and the name its
    source declared (a layer base, a property map), empty for the others."""

    values: np.ndarray
    transform: tuple[float, float, float, float, float, float]
    crs: str | None
    nodata: float | None
    name: str = ""

    @property
    def shape(self) -> tuple[int, int]:
        return self.values.shape

    @property
    def dx(self) -> float:
        return float(abs(self.transform[0]))

    @property
    def bounds(self) -> tuple[float, float, float, float]:
        a, _, c, _, e, f = self.transform
        rows, cols = self.values.shape
        return (c, f + e * rows, c + a * cols, f)


@dataclass(frozen=True)
class Site:
    """The DEM of a site and its outline, in metres, row 0 at the north."""

    dem: np.ndarray  # (rows, columns) float64
    xmin: float
    ymax: float
    dx: float
    dy: float
    crs: str
    nodata: float
    outline: object  # shapely Polygon of the domain
    outlet: tuple[float, float] | None = None  # the snapped outlet
    name: str = "site"
    synthetic: bool = False
    # the whole DEM the terrain engine routed and what it built on that grid (None for a
    # synthetic site): the ground, the conditioned DEM, the D8 pointer (int16) and the
    # accumulation (float32). `dem` is the window of the domain in it.
    routed: Raster | None = None
    conditioned: Raster | None = None
    pointer: Raster | None = None
    accumulation: Raster | None = None
    polygons: dict[str, object] = field(default_factory=dict)  # watershed, box, buffers, contour
    rasters: dict[str, Raster] = field(default_factory=dict)  # the clipped rasters of the domain
    network: object | None = None  # GeoDataFrame of the stream network drawn from the DEM
    metadata: dict[str, str] = field(default_factory=dict)  # the geographic step record
    files: tuple[Path, ...] = ()  # the files the DEM was read from
    provenance: tuple = ()  # where each of them comes from, the entries of `data.source`

    @property
    def shape(self) -> tuple[int, int]:
        return self.dem.shape

    @property
    def transform(self) -> tuple[float, float, float, float, float, float]:
        """Affine transform in rasterio order (a, b, c, d, e, f)."""
        return (self.dx, 0.0, self.xmin, 0.0, -self.dy, self.ymax)

    @property
    def bounds(self) -> tuple[float, float, float, float]:
        rows, cols = self.dem.shape
        return (self.xmin, self.ymax - rows * self.dy, self.xmin + cols * self.dx, self.ymax)


def window_of(raster: Raster, site: Site) -> np.ndarray:
    """The pixels of `raster` under the DEM of `site`, a window of the same grid."""
    row = round((raster.transform[5] - site.ymax) / site.dy)
    col = round((site.xmin - raster.transform[2]) / site.dx)
    rows, cols = site.shape
    return raster.values[row : row + rows, col : col + cols]


def topography(domain: SyntheticDomain) -> np.ndarray:
    """Elevation of each cell of a synthetic site, float64, row 0 at the north: the flat
    base, the plane rising to the west, or the dome of the island (crest at the centre,
    shoreline at `island_radius`, sea floor outside)."""
    length_x, length_y = float(domain.size[0]), float(domain.size[1])
    nx, ny = domain.cells
    nrow, ncol = ny, nx
    if domain.shape == "flat":
        return np.full((nrow, ncol), float(domain.base_elevation), dtype=float)
    if domain.shape == "linear":
        coord = np.zeros((1,)) if ncol == 1 else np.linspace(1.0, 0.0, ncol, dtype=float)
        coord = np.broadcast_to(coord, (nrow, ncol)).copy()
        return float(domain.base_elevation) + float(domain.right_to_left_amplitude) * coord
    dx, dy = length_x / nx, length_y / ny
    xmin, ymin = float(domain.corner[0]), float(domain.corner[1])
    x = xmin + (np.arange(ncol, dtype=float) + 0.5) * dx
    y = ymin + length_y - (np.arange(nrow, dtype=float) + 0.5) * dy
    xx, yy = np.meshgrid(x, y)
    cx = domain.center_x if domain.center_x is not None else xmin + 0.5 * length_x
    cy = domain.center_y if domain.center_y is not None else ymin + 0.5 * length_y
    radius = (
        domain.island_radius if domain.island_radius is not None else 0.35 * min(length_x, length_y)
    )
    rr = np.sqrt((xx - cx) ** 2 + (yy - cy) ** 2)
    land = domain.crest_elevation * np.sqrt(np.maximum(0.0, 1.0 - (rr / radius) ** 2))
    return np.where(rr <= radius, land, domain.base_elevation)


def synthetic_site(domain: SyntheticDomain, crs: str | None = None) -> Site:
    """The site of a synthetic case: its formula DEM and the rectangle as outline."""
    from shapely.geometry import box

    length_x, length_y = float(domain.size[0]), float(domain.size[1])
    nx, ny = domain.cells
    xmin, ymin = float(domain.corner[0]), float(domain.corner[1])
    xmax, ymax = xmin + length_x, ymin + length_y
    return Site(
        dem=topography(domain),
        xmin=xmin,
        ymax=ymax,
        dx=length_x / nx,
        dy=length_y / ny,
        crs=crs or SYNTHETIC_CRS,
        nodata=DEM_NODATA,
        outline=box(xmin, ymin, xmax, ymax),
        name="site",
        synthetic=True,
    )


def read_dem(path: Path) -> tuple[np.ndarray, tuple, str, float]:
    """A single-band DEM raster as (float64 values with NaN on no-data, transform, CRS,
    nodata). Refused when the CRS is not projected in metres or the grid is not
    north-up."""
    import rasterio

    with rasterio.open(path) as src:
        values = src.read(1).astype(np.float64)
        nodata = src.nodata if src.nodata is not None else DEM_NODATA
        values[values == nodata] = np.nan
        if src.crs is None or not src.crs.is_projected:
            raise ValueError(f"{path}: the DEM needs a projected CRS in metres, got {src.crs}")
        if src.transform.e >= 0:
            raise ValueError(
                f"{path}: the DEM must have its north at the top (negative y pixel size)"
            )
        return values, tuple(src.transform)[:6], src.crs.to_string(), float(nodata)


def read_raster(path: Path) -> Raster:
    """Band 1 of a file with the dtype of the file, and NaN on the no-data cells of a float."""
    import rasterio

    with rasterio.open(path) as src:
        values = src.read(1)
        nodata = src.nodata
        if values.dtype.kind == "f" and nodata is not None:
            values[values == nodata] = np.nan
        crs = src.crs.to_string() if src.crs else None
        return Raster(values, tuple(src.transform)[:6], crs, nodata)
