# -----------------------------------------------------------------------------
# Copyright (c) 2023 Alexandre Gauvain, Ronan Abhervé, Jean-Raynald de Dreuzy
#
# This program and the accompanying materials are made available under the
# terms of the Eclipse Public License 2.0 which is available at
# http://www.eclipse.org/legal/epl-2.0, or the Apache License, Version 2.0
# which is available at https://www.apache.org/licenses/LICENSE-2.0.
#
# SPDX-License-Identifier: EPL-2.0 OR Apache-2.0
# -----------------------------------------------------------------------------
# -----------------------------------------------------------------------------
# Copyright © PyHelp Project Contributors
# https://github.com/cgq-qgc/pyhelp
#
# This file is part of PyHELP.
# Licensed under the terms of the MIT License.
# -----------------------------------------------------------------------------

"""The results of a PyHELP run: monthly and yearly budgets, the balance, the gauge, the NetCDF.

The daily Dataset `pyhelp.run` returns is aggregated here by month and by year (the HELP
monthly totals are the sums of the daily values). A cell that did not run holds NaN
everywhere and no mean or sum over the grid counts it: the aggregations keep it NaN.
`water_balance` closes the budget of each cell over the whole simulation,
P = ET + runoff + drainage + recharge + change of storage, reading the storage the Dataset
carries, never the workdir again. `yearly_streamflow` compares the simulated yearly flow
per unit area with a gauge, and `plot_yearly_streamflow` draws it on a
`matplotlib.figure.Figure`. `write_recharge` writes the daily grid as a NetCDF that
`[data.recharge] source = "file"` reads: the variable `recharge` in mm/day on x/y
coordinates, with the CRS in a `spatial_ref` grid-mapping variable, and a value under
every cell (the NaN cells are filled from the nearest cell that ran), so a model whose
domain is buffered around the catchment reads no nodata.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd

from hydromodpy.errors import DataError

from .simulate import DAILY_VARS
from .weather import Weather, nearest_column

CM_TO_MM = 10.0  # the HELP storage is printed in cm, the fluxes in mm


def _resample_sum(daily, freq: str):
    """Sum the time variables of *daily* per period, NaN where a cell did not run."""
    flux = [name for name in daily.data_vars if "time" in daily[name].dims]
    out = daily[flux].resample(time=freq).sum(min_count=1)
    for name in daily.data_vars:
        if name not in flux:
            out[name] = daily[name]
    return out


def monthly(daily):
    """The monthly totals in mm/month: the sum of the daily values of each month."""
    return _resample_sum(daily, "MS")


def yearly(daily):
    """The yearly totals in mm/year: the sum of the daily values of each year."""
    return _resample_sum(daily, "YS")


def water_balance(daily) -> pd.DataFrame:
    """Close the water balance of every simulated cell over the whole period, in mm.

    For each cell, precip = evapo + runoff + drainage + recharge + change of storage,
    the change of storage being read from the storage_start and storage_end variables the
    Dataset carries (in cm). The last row `area` is the mean over the cells, in mm
    over the study area.
    """
    for name in ("storage_start", "storage_end"):
        if name not in daily:
            raise DataError(
                f"the Dataset carries no {name}: it comes from pyhelp.write_recharge, which "
                "keeps only the daily fluxes, run pyhelp.run for the water balance",
                code="E201",
            )
    cids = daily["cid"].values if "cid" in daily.coords else None
    rows = {}
    for yi in range(daily.sizes["y"]):
        for xi in range(daily.sizes["x"]):
            if cids is not None and cids[yi, xi] == "":
                continue
            cid = str(cids[yi, xi]) if cids is not None else f"{yi}_{xi}"
            cell = daily.isel(y=yi, x=xi)
            sums = {
                var: float(cell[var].sum(min_count=1))
                for var in ("precip", "evapo", "runoff", "drainage", "recharge")
            }
            delta = CM_TO_MM * (
                float(daily["storage_end"].isel(y=yi, x=xi))
                - float(daily["storage_start"].isel(y=yi, x=xi))
            )
            rows[cid] = {
                **sums,
                "delta_storage": delta,
                "residual": sums["precip"]
                - sums["evapo"]
                - sums["runoff"]
                - sums["drainage"]
                - sums["recharge"]
                - delta,
            }
    table = pd.DataFrame(rows).T
    table.index.name = "cid"
    table.loc["area"] = table.mean(numeric_only=True)
    return table


def surface_water_cells(
    grid: pd.DataFrame, weather: Weather, evp_surf: float = 650.0
) -> pd.DataFrame:
    """The yearly budget of the surface water cells (context = 0), in mm/year.

    A surface water cell is not run in HELP: its rain is the nearest weather series, its
    evaporation is `evp_surf` mm/year and its runoff is the rain above it.
    """
    cells = grid[grid["context"] == 0]
    years = weather.precip.index.year.to_numpy()
    rows = {}
    for _, row in cells.iterrows():
        lat, lon = nearest_column(weather.precip, float(row["lat_dd"]), float(row["lon_dd"]))
        rain = weather.precip[(lat, lon)].to_numpy()
        table = {}
        for year in np.unique(years):
            selected = rain[years == year]
            table[int(year)] = {
                "rain": float(selected.sum()),
                "evapo": evp_surf,
                "runoff": float(selected.sum()) - evp_surf,
            }
        rows[str(row["cid"])] = pd.DataFrame(table).T
    if not rows:
        return pd.DataFrame(columns=pd.MultiIndex.from_arrays([[], []], names=["cid", None]))
    frame = pd.concat(rows, axis=1)
    frame.index.name = "year"
    return frame


def yearly_streamflow(
    daily,
    grid: pd.DataFrame | None = None,
    weather: Weather | None = None,
    evp_surf: float = 650.0,
    gauge: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """The simulated yearly streamflow per unit area, in mm/year, against a gauge.

    The total flow is runoff + drainage + recharge, the baseflow drainage + recharge, the
    lateral drainage and the recharge being the daily values summed by year. The
    surface water cells of the grid (context = 0), computed by `surface_water_cells`,
    add their rain, evaporation and runoff, and the area mean divides by all the cells
    of the grid, them included. `gauge` is a DataFrame indexed by year with the columns
    qtot_obs and qbase_obs; its columns are joined to the result.
    """
    if gauge is not None:
        missing = [c for c in ("qtot_obs", "qbase_obs") if c not in gauge.columns]
        if missing:
            raise DataError(
                f"the gauge holds no column {missing[0]}: give qtot_obs and qbase_obs per "
                "year, or none",
                code="E201",
            )
    yearly_flux = yearly(daily)
    n_run = int(np.count_nonzero(~np.isnan(yearly_flux["recharge"].isel(time=0).values)))
    total = n_run
    precip = yearly_flux["precip"].sum(("y", "x"))
    evapo = yearly_flux["evapo"].sum(("y", "x"))
    runoff = yearly_flux["runoff"].sum(("y", "x"))
    drainage = yearly_flux["drainage"].sum(("y", "x"))
    recharge = yearly_flux["recharge"].sum(("y", "x"))
    if grid is not None and weather is not None and (grid["context"] == 0).any():
        surf = surface_water_cells(grid, weather, evp_surf)
        total += int((grid["context"] == 0).sum())
        precip = precip + surf.xs("rain", level=1, axis=1).sum(axis=1)
        evapo = evapo + surf.xs("evapo", level=1, axis=1).sum(axis=1)
        runoff = runoff + surf.xs("runoff", level=1, axis=1).sum(axis=1)
    if total == 0:
        raise DataError(
            "no cell to average the streamflow on: the Dataset holds no simulated cell",
            code="E201",
        )
    table = pd.DataFrame(
        {
            "precip": precip / total,
            "evapo": evapo / total,
            "qtot_sim": (runoff + drainage + recharge) / total,
            "qbase_sim": (drainage + recharge) / total,
        }
    )
    table.index = pd.Index(pd.DatetimeIndex(yearly_flux["time"].values).year, name="year")
    if gauge is not None:
        table = table.join(gauge)
    return table


def plot_yearly_streamflow(table: pd.DataFrame, figname: str | Path | None = None):
    """Draw the simulated against the observed yearly total and base flow, mm/year.

    Returns the `matplotlib.figure.Figure`; with *figname* the figure is also saved there.
    """
    from matplotlib.figure import Figure

    fig = Figure(figsize=(9, 5.5))
    ax = fig.add_subplot()
    years = table.index.to_numpy()
    if "qtot_obs" in table:
        ax.plot(
            years,
            table["qtot_obs"],
            lw=2,
            linestyle="--",
            color="#3690c0",
            label="Observed total flow",
        )
        ax.plot(
            years,
            table["qbase_obs"],
            lw=2,
            linestyle="--",
            color="#ef6548",
            label="Observed baseflow",
        )
    ax.plot(
        years, table["qtot_sim"], lw=2, linestyle="-", color="#034e7b", label="Simulated total flow"
    )
    ax.plot(
        years, table["qbase_sim"], lw=2, linestyle="-", color="#990000", label="Simulated baseflow"
    )
    ax.set_xlabel("Years")
    ax.set_ylabel("Flow per unit area (mm/yr)")
    ax.grid(axis="y", color=[0.35, 0.35, 0.35], ls="-", lw=0.5)
    ax.legend(frameon=False, ncol=2, loc="upper left", bbox_to_anchor=(0, 1))
    if figname is not None:
        fig.savefig(figname)
    return fig


def _fill_nearest(ds):
    """Fill every NaN cell of a (y, x) variable with the series of the nearest valued cell."""
    from scipy.spatial import cKDTree

    xx, yy = np.meshgrid(ds["x"].values, ds["y"].values)
    points = np.column_stack([xx.ravel(), yy.ravel()])
    for name in list(ds.data_vars):
        var = ds[name]
        if "y" not in var.dims or "x" not in var.dims:
            continue
        values = var.values
        flat = values.reshape(values.shape[0], -1) if "time" in var.dims else values.reshape(1, -1)
        valued = np.isfinite(flat).any(axis=0)
        if valued.all() or not valued.any():
            continue
        _, nearest = cKDTree(points[valued]).query(points[~valued])
        filled = flat.copy()
        filled[:, ~valued] = flat[:, valued][:, nearest]
        ds[name].values = filled.reshape(values.shape)
    return ds


def write_recharge(daily, path: str | Path, compress: int = 4, *, fill: str = "nearest") -> Path:
    """Write the daily Dataset as a NetCDF that `[data.recharge] source = "file"` reads.

    The daily fluxes are written in mm/day on the (time, y, x) coordinates of the
    Dataset, with a `nodata` attribute and a `spatial_ref` grid-mapping variable
    carrying the CRS of the grid. The variable `recharge` is the one a project points
    at. With *fill* = "nearest" (the default), every cell the run left NaN takes the
    series of the nearest cell that ran, so the file holds a value under every cell a
    buffered model domain reads; with "none" the NaN are kept and the model refuses
    them.
    """
    import xarray as xr
    from pyproj import CRS

    if fill not in ("nearest", "none"):
        raise DataError(
            f"fill = {fill!r} is unknown: give 'nearest' to fill the cells that did not run "
            "from the nearest cell that did, or 'none' to keep the NaN",
            code="E201",
        )
    crs = daily.attrs.get("crs")
    if not crs:
        raise DataError(
            "the Dataset carries no CRS: build the grid with pyhelp.cells, or set "
            "daily.attrs['crs'] to the CRS of its x/y coordinates",
            code="E201",
        )
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    wkt = CRS.from_user_input(str(crs)).to_wkt()
    ds = daily[[name for name in DAILY_VARS if name in daily.data_vars]].copy()
    ds.attrs = {}  # only the CRS and the GeoTransform go to the file, a `transform`
    # attribute would make xarray expose the Dataset as a raster to its readers
    if fill == "nearest":
        ds = _fill_nearest(ds)
    ds["spatial_ref"] = xr.DataArray(np.int32(0), attrs={"crs_wkt": wkt, "spatial_ref": wkt})
    encoding = {}
    for var in ds.data_vars:
        if var == "spatial_ref":
            continue
        ds[var].attrs.update(units="mm/day", nodata="nan", grid_mapping="spatial_ref")
        encoding[var] = {
            "dtype": "float32",
            "zlib": compress > 0,
            "complevel": int(compress),
            "_FillValue": np.float32(np.nan),
        }
    transform = daily.attrs.get("transform")
    if transform:
        ds.attrs["GeoTransform"] = ", ".join(str(v) for v in transform)
    ds.attrs["crs"] = str(crs)
    ds.to_netcdf(path, encoding=encoding)
    return path
