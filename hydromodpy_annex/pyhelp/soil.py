"""The soil and vegetation of a HELP cell, and the input grid as a DataFrame.

A HELP cell is one vertical column. `Layer` holds the properties of one soil layer
in the units of the HELP D10 input file (thickness and lateral distance in cm, the
saturated hydraulic conductivity in cm/s, the slope in percent, the porosities and the
field capacity and wilting point as volume fractions). `Soil` adds the surface
conditions: the curve number of the runoff, the leaf area index and the evaporative
zone depth of the evapotranspiration, the growing season and the wind and humidity the
HELP PET routine needs. `cells` spreads one `Soil` over the pixels of a DEM inside a
catchment and returns the grid as a DataFrame, one row per pixel, that the user edits
like any table before calling `pyhelp.run`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd

from hydromodpy.errors import DataError, NotFoundError


@dataclass(frozen=True)
class Layer:
    """One soil layer of a HELP cell, in the units of the D10 input file."""

    lay_type: int = 1  # HELP layer type, 1 = vertical percolation
    thick: float = 100.0  # layer thickness, cm
    poro: float = 0.45  # porosity, vol/vol
    fc: float = 0.23  # field capacity, vol/vol
    wp: float = 0.116  # wilting point, vol/vol
    ksat: float = 0.0  # saturated hydraulic conductivity, cm/s
    dist_dr: float = 50.0  # distance to the drain, cm
    slope: float = 35.0  # slope of the drain, percent


@dataclass(frozen=True)
class Soil:
    """The soil and vegetation of every cell of a homogeneous grid.

    `layers` holds the soil layers from the surface down, at most a handful: HELP reads
    one D10 block per layer. The other fields are the D11 evapotranspiration inputs.
    """

    CN: float = 55.0  # curve number of the surface runoff, -
    LAI: float = 2.4  # maximum leaf area index, m2/m2
    EZD: float = 44.5  # evaporative zone depth, cm
    growth_start: int = 140  # first julian day of the growing season
    growth_end: int = 280  # last julian day of the growing season
    wind: float = 2.5  # average wind speed, km/h
    hum1: float = 60.0  # average relative humidity, 1st quarter, percent
    hum2: float = 65.0  # 2nd quarter, percent
    hum3: float = 70.0  # 3rd quarter, percent
    hum4: float = 70.0  # 4th quarter, percent
    layers: tuple[Layer, ...] = field(default_factory=lambda: (Layer(),))

    def as_columns(self) -> dict:
        """The flat grid columns of this soil: one column per layer attribute."""
        columns = {
            "growth_start": self.growth_start,
            "growth_end": self.growth_end,
            "wind": self.wind,
            "hum1": self.hum1,
            "hum2": self.hum2,
            "hum3": self.hum3,
            "hum4": self.hum4,
            "LAI": self.LAI,
            "EZD": self.EZD,
            "CN": self.CN,
            "nlayer": len(self.layers),
        }
        for i, layer in enumerate(self.layers, start=1):
            columns[f"lay_type{i}"] = layer.lay_type
            columns[f"thick{i}"] = layer.thick
            columns[f"poro{i}"] = layer.poro
            columns[f"fc{i}"] = layer.fc
            columns[f"wp{i}"] = layer.wp
            columns[f"ksat{i}"] = layer.ksat
            columns[f"dist_dr{i}"] = layer.dist_dr
            columns[f"slope{i}"] = layer.slope
        return columns


def cells(
    dem: str | Path,
    catchment: str | Path | None,
    soil: Soil,
    *,
    run: int = 1,
    context: int = 1,
) -> pd.DataFrame:
    """Build the input grid: one row per pixel of *dem* inside *catchment*.

    Parameters
    ----------
    dem : path to a DEM raster. Its CRS and pixel size define the cells of the grid;
        the pixel centres become the x and y columns in the CRS of the DEM, and their
        lon/lat the lat_dd and lon_dd columns the weather files are matched to.
    catchment : path to a vector file (GeoPackage, shapefile) of the catchment polygon,
        or None for the whole DEM. The polygon is reprojected on the DEM CRS.
    soil : the `Soil` spread over every cell, as flat columns the user can edit.
    run : the run column, 1 for the cells HELP runs, 0 for the cells it does not. A
        surface water cell (context = 0) is never run in HELP, so `run` is set to 0
        for it whatever the argument says.
    context : the context column, 0 = surface water, 1 = hillslope, 2 = next to a stream.

    Returns
    -------
    pd.DataFrame
        Columns cid, lat_dd, lon_dd, x, y, run, context and the soil columns. The
        DataFrame attributes carry the CRS and the affine transform of the DEM, which
        `pyhelp.write_recharge` writes into the NetCDF.
    """
    import geopandas as gpd
    import rasterio
    from pyproj import Transformer
    from rasterio.features import geometry_mask

    dem = Path(dem)
    if not dem.is_file():
        raise NotFoundError(f"the DEM {dem} is not a file: give the path of a raster", code="E211")
    with rasterio.open(dem) as src:
        transform, crs = src.transform, src.crs
        if crs is None:
            raise DataError(f"{dem.name} declares no CRS: write it in the file", code="E201")
        height, width = src.height, src.width
        if catchment is None:
            inside = np.ones((height, width), dtype=bool)
        else:
            catchment = Path(catchment)
            if not catchment.is_file():
                raise NotFoundError(
                    f"the catchment {catchment} is not a file: give a GeoPackage or a shapefile",
                    code="E211",
                )
            polygon = gpd.read_file(catchment).to_crs(crs)
            inside = geometry_mask(
                polygon.geometry, out_shape=(height, width), transform=transform, invert=True
            )
    rows, cols = np.nonzero(inside)
    if len(rows) == 0:
        raise DataError(
            f"no pixel of {dem.name} lies inside the catchment: the grid would be empty",
            code="E201",
        )
    x = transform.c + transform.a * (cols + 0.5)
    y = transform.f + transform.e * (rows + 0.5)
    to_ll = Transformer.from_crs(crs, 4326, always_xy=True)
    lon, lat = to_ll.transform(x, y)

    grid = pd.DataFrame(
        {
            "cid": [str(i) for i in range(1, len(rows) + 1)],
            "lat_dd": lat,
            "lon_dd": lon,
            "x": x,
            "y": y,
            "run": 0 if context == 0 else run,
            "context": context,
        }
    )
    for name, value in soil.as_columns().items():
        grid[name] = value
    grid.attrs["crs"] = str(crs)
    grid.attrs["transform"] = tuple(transform)[:6]
    return grid
