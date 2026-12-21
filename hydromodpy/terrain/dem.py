"""The digital elevation model of a site, read from a raster or built from a formula.

A `Site` holds the DEM as a float64 array with row 0 at the north, its transform and CRS,
the outline of the domain and the outlet when there is one. A synthetic site is a
rectangle whose elevation follows a closed formula (flat, linear, radial island), which is
how the demo and the analytical cases are built.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, model_validator

from hydromodpy.units import Length


class SyntheticGrid(BaseModel):
    """[geographic.synthetic.grid] the raster of a synthetic site."""

    model_config = ConfigDict(extra="forbid")
    length_x: Length = Field(100.0, gt=0, description="Width of the domain, in m.")
    length_y: Length = Field(1.0, gt=0, description="Height of the domain, in m.")
    nx: int = Field(100, gt=0, description="Number of raster columns.")
    ny: int = Field(1, gt=0, description="Number of raster rows, 1 makes a cross-section.")
    xmin: float = Field(0.0, description="West edge, in m.")
    ymin: float = Field(0.0, description="South edge, in m.")
    crs: str = Field("EPSG:2154", description="Projected CRS of the site.")
    nodata: float = Field(-9999.0, description="No-data value of the raster.")

    @model_validator(mode="after")
    def _square_cells(self) -> SyntheticGrid:
        if abs(self.length_x / self.nx - self.length_y / self.ny) > 1e-12:
            raise ValueError(
                "a synthetic site needs square cells, so length_x / nx must equal "
                "length_y / ny. Change nx or ny"
            )
        return self


class FlatTopography(BaseModel):
    """One constant elevation."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["flat"] = "flat"
    base_elevation: float = Field(20.0, description="Elevation of the ground, in m.")


class LinearTopography(BaseModel):
    """A plane that rises from right (east) to left (west)."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["linear"] = "linear"
    base_elevation: float = Field(20.0, description="Elevation on the east edge, in m.")
    right_to_left_amplitude: float = Field(
        0.0, description="Rise from the east to the west edge, in m."
    )


class RadialIslandTopography(BaseModel):
    """A circular island in a sea of constant depth."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["radial_island"] = "radial_island"
    base_elevation: float = Field(-1.0, lt=0, description="Sea floor elevation, in m.")
    island_radius: Length | None = Field(
        None, gt=0, description="Shoreline radius in m, 35 % of the smallest length by default."
    )
    crest_elevation: float = Field(10.0, gt=0, description="Elevation at the centre, in m.")
    center_x: Length | None = Field(
        None, description="x of the centre in m, the grid middle by default."
    )
    center_y: Length | None = Field(
        None, description="y of the centre in m, the grid middle by default."
    )


class SyntheticSite(BaseModel):
    """[geographic.synthetic] a rectangle with an analytical topography."""

    model_config = ConfigDict(extra="forbid")
    case_id: str = Field("flat20", description="Name of the synthetic site.")
    grid: SyntheticGrid = Field(default_factory=SyntheticGrid)
    topography: FlatTopography | LinearTopography | RadialIslandTopography = Field(
        default_factory=FlatTopography, discriminator="kind"
    )


@dataclass(frozen=True)
class Raster:
    """One band of a raster in memory: values, affine transform, CRS and no-data value.

    `values` keeps the dtype of the file or of the tool that wrote it (float64 DEM,
    int16 D8 pointer, float32 accumulation). Row 0 is at the north. `transform` is the
    rasterio order (a, b, c, d, e, f): x = a * col + c, y = e * row + f.
    """

    values: np.ndarray
    transform: tuple[float, float, float, float, float, float]
    crs: str | None
    nodata: float | None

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
    """The DEM of a site and its outline. Arrays in metres, row 0 at the north."""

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
    # What the terrain engine built on the whole DEM (None for a synthetic site):
    # the conditioned DEM, the D8 pointer (int16) and the accumulation (float32).
    conditioned: Raster | None = None
    pointer: Raster | None = None
    accumulation: Raster | None = None
    # Named polygons of the domain, as the v2 names its shapefiles: watershed,
    # watershed_buff, watershed_box, watershed_box_buff.
    polygons: dict[str, object] = field(default_factory=dict)
    # Rasters clipped to the domain, as the v2 names its files: watershed_dem,
    # watershed_fill, watershed_direc, watershed_box_buff_dem, river_streams, ...
    rasters: dict[str, Raster] = field(default_factory=dict)
    network: object | None = None  # GeoDataFrame of the stream network drawn from the DEM
    metadata: dict[str, str] = field(default_factory=dict)  # the v2 geographic metadata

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


def topography(options: SyntheticSite) -> np.ndarray:
    """Elevation of each raster cell of a synthetic site, float64, row 0 at the north."""
    g, t = options.grid, options.topography
    nrow, ncol = g.ny, g.nx
    if t.kind == "flat":
        return np.full((nrow, ncol), float(t.base_elevation), dtype=float)
    if t.kind == "linear":
        coord = np.zeros((1,)) if ncol == 1 else np.linspace(1.0, 0.0, ncol, dtype=float)
        coord = np.broadcast_to(coord, (nrow, ncol)).copy()
        return float(t.base_elevation) + float(t.right_to_left_amplitude) * coord
    dx, dy = g.length_x / g.nx, g.length_y / g.ny
    x = g.xmin + (np.arange(ncol, dtype=float) + 0.5) * dx
    y = g.ymin + (np.arange(nrow, dtype=float) + 0.5) * dy
    xx, yy = np.meshgrid(x, y)
    cx = t.center_x if t.center_x is not None else 0.5 * (g.xmin + (g.xmin + g.length_x))
    cy = t.center_y if t.center_y is not None else 0.5 * (g.ymin + (g.ymin + g.length_y))
    radius = t.island_radius if t.island_radius is not None else 0.35 * min(g.length_x, g.length_y)
    rr = np.sqrt((xx - cx) ** 2 + (yy - cy) ** 2)
    land = t.crest_elevation * np.sqrt(np.maximum(0.0, 1.0 - (rr / radius) ** 2))
    return np.where(rr <= radius, land, t.base_elevation)


def synthetic_site(options: SyntheticSite, crs: str | None = None) -> Site:
    """The site of a synthetic case: its formula DEM and the rectangle as outline."""
    from shapely.geometry import box

    g = options.grid
    dx, dy = float(g.length_x) / float(g.nx), float(g.length_y) / float(g.ny)
    xmax, ymax = g.xmin + g.length_x, g.ymin + g.length_y
    return Site(
        dem=topography(options),
        xmin=float(g.xmin),
        ymax=float(ymax),
        dx=dx,
        dy=dy,
        crs=crs or g.crs,
        nodata=float(g.nodata),
        outline=box(g.xmin, g.ymin, xmax, ymax),
        name=options.case_id,
        synthetic=True,
    )


def read_dem(path: Path) -> tuple[np.ndarray, tuple, str, float]:
    """A single-band DEM raster: (float64 values with NaN on no-data, transform, CRS, nodata)."""
    import rasterio

    with rasterio.open(path) as src:
        values = src.read(1).astype(np.float64)
        nodata = src.nodata if src.nodata is not None else -9999.0
        values[values == nodata] = np.nan
        if src.crs is None or not src.crs.is_projected:
            raise ValueError(f"{path}: the DEM needs a projected CRS in metres, got {src.crs}")
        if src.transform.e >= 0:
            raise ValueError(
                f"{path}: the DEM must have its north at the top (negative y pixel size)"
            )
        return values, tuple(src.transform)[:6], src.crs.to_string(), float(nodata)


def write_dem(
    path: Path, site: Site, values: np.ndarray | None = None, dtype: str = "float32"
) -> Path:
    """Write the DEM of a site (or another array on its raster) as a GeoTIFF."""
    import rasterio
    from rasterio.transform import Affine

    data = site.dem if values is None else values
    data = np.where(np.isfinite(data), data, site.nodata).astype(dtype)
    profile = {
        "driver": "GTiff",
        "height": data.shape[0],
        "width": data.shape[1],
        "count": 1,
        "dtype": dtype,
        "crs": site.crs,
        "transform": Affine(*site.transform),
        "nodata": site.nodata,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    with rasterio.open(path, "w", **profile) as dst:
        dst.write(data, 1)
    return path


def pixel_centres(site: Site) -> tuple[np.ndarray, np.ndarray]:
    """x of each column centre and y of each row centre."""
    rows, cols = site.dem.shape
    x = site.xmin + (np.arange(cols) + 0.5) * site.dx
    y = site.ymax - (np.arange(rows) + 0.5) * site.dy
    return x, y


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
