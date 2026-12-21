"""The digital elevation model of a site, read from a raster or built from a formula.

A `Site` holds the DEM as a float64 array with row 0 at the north, its transform and CRS,
the outline of the domain and the outlet when there is one. A synthetic site is a
rectangle whose elevation follows a closed formula (flat, linear, radial island), which is
how the demo and the analytical cases are built.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field


class SyntheticGrid(BaseModel):
    """[geographic.synthetic.grid] the raster of a synthetic site."""

    model_config = ConfigDict(extra="forbid")
    length_x: float = Field(1000.0, gt=0, description="Width of the domain, in m.")
    length_y: float = Field(1000.0, gt=0, description="Height of the domain, in m.")
    nx: int = Field(20, gt=0, description="Number of raster columns.")
    ny: int = Field(20, gt=0, description="Number of raster rows.")
    xmin: float = Field(0.0, description="West edge, in m.")
    ymin: float = Field(0.0, description="South edge, in m.")
    crs: str = Field("EPSG:2154", description="Projected CRS of the site.")
    nodata: float = Field(-9999.0, description="No-data value of the raster.")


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
    island_radius: float | None = Field(
        None, gt=0, description="Shoreline radius in m, 35 % of the smallest length by default."
    )
    crest_elevation: float = Field(10.0, gt=0, description="Elevation at the centre, in m.")
    center_x: float | None = Field(
        None, description="x of the centre in m, the grid middle by default."
    )
    center_y: float | None = Field(
        None, description="y of the centre in m, the grid middle by default."
    )


class SyntheticSite(BaseModel):
    """[geographic.synthetic] a rectangle with an analytical topography."""

    model_config = ConfigDict(extra="forbid")
    case_id: str = Field("synthetic", description="Name of the synthetic site.")
    grid: SyntheticGrid = Field(default_factory=SyntheticGrid)
    topography: FlatTopography | LinearTopography | RadialIslandTopography = Field(
        default_factory=FlatTopography, discriminator="kind"
    )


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
    outlet: tuple[float, float] | None = None
    name: str = "site"
    synthetic: bool = False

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
    cx = t.center_x if t.center_x is not None else 0.5 * (2 * g.xmin + g.length_x)
    cy = t.center_y if t.center_y is not None else 0.5 * (2 * g.ymin + g.length_y)
    radius = t.island_radius if t.island_radius is not None else 0.35 * min(g.length_x, g.length_y)
    rr = np.sqrt((xx - cx) ** 2 + (yy - cy) ** 2)
    land = t.crest_elevation * np.sqrt(np.maximum(0.0, 1.0 - (rr / radius) ** 2))
    return np.where(rr <= radius, land, t.base_elevation)


def synthetic_site(options: SyntheticSite, crs: str | None = None) -> Site:
    """The site of a synthetic case: its formula DEM and the rectangle as outline."""
    from shapely.geometry import box

    g = options.grid
    dx, dy = float(g.length_x) / float(g.nx), float(g.length_y) / float(g.ny)
    if abs(dx - dy) > 1e-12:
        raise ValueError(f"a synthetic site needs square pixels, got dx={dx} and dy={dy}")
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
