"""The PyHELP recharge model in the annex: HELP 3.07 run cell by cell, as plain functions.

HELP (Hydrologic Evaluation of Landfill Performance, version 3.07) is a one-dimensional
vertical water-budget column model: precipitation is partitioned into surface runoff
(curve number), evapotranspiration from the evaporative zone, lateral drainage and
percolation through the soil layers, the last one being the recharge to the aquifer.
Reference: Schroeder, S.A., Peyton, R.L., Wlosinski, J.H., and Hunt, R.J. (1994),
"HELP model documentation, user's guide for version 3", US Army Corps of Engineers.
The Python driver around the Fortran extension is PyHELP (Gosselin, cgq-qgc/pyhelp);
the files that hold its code keep its MIT licence header.

The call:

    grid = pyhelp.cells(dem, catchment, pyhelp.Soil(CN=55, LAI=2.4, ...))  # one row per pixel
    weather = pyhelp.weather_from_csv(precip, airtemp, solrad)             # or weather_from_era5
    daily = pyhelp.run(grid, weather, workdir, processes=4)  # xarray Dataset (time, y, x), mm/day
    pyhelp.write_recharge(daily, "recharge.nc")  # read by [data.recharge] source = "file"

`grid` is a plain pandas DataFrame the user edits like any table: one row per cell, the
soil and vegetation columns of `Soil` plus cid, lat_dd, lon_dd, x, y, run and context.
`run` writes the HELP input files (D4 precipitation, D7 temperature, D13 solar radiation,
D10 soil and design, D11 evapotranspiration), runs the Fortran extension in one process
per cell and reads the daily and monthly results back.
"""

from .binary import help3o
from .results import (
    monthly,
    plot_yearly_streamflow,
    surface_water_cells,
    water_balance,
    write_recharge,
    yearly,
    yearly_streamflow,
)
from .simulate import read_daily_out, read_monthly_out, read_storage_out, run
from .soil import Layer, Soil, cells
from .weather import Weather, weather_from_csv, weather_from_era5

__all__ = [
    "Layer",
    "Soil",
    "Weather",
    "cells",
    "help3o",
    "monthly",
    "plot_yearly_streamflow",
    "read_daily_out",
    "read_monthly_out",
    "read_storage_out",
    "run",
    "surface_water_cells",
    "water_balance",
    "weather_from_csv",
    "weather_from_era5",
    "write_recharge",
    "yearly",
    "yearly_streamflow",
]
