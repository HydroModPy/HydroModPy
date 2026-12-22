"""Play project.toml one step at a time on the Canut: the catchment, the record of the gauge,
the five layers and the K the solver reads in each, another recharge solved in memory. Then
keep the run of the file, read it, and ask it two figures and the travel times of the particles.

    python py1_run_and_plot.py
"""

# %% Setup

import dataclasses
from pathlib import Path

import numpy as np
import pandas as pd

import hydromodpy as hmp

HERE = Path(__file__).resolve().parent
FIGURES = HERE / "summary" / "figures"
FIGURES.mkdir(parents=True, exist_ok=True)
PROJECT = HERE / "project.toml"

# %% The project, prepared

project = hmp.config.load(PROJECT)
prepared = hmp.prepare(project)
site, grid, model = prepared.site, prepared.grid, prepared.model
area_km2 = site.polygons["watershed"].area / 1e6
print(f"catchment {site.name}: {area_km2:.1f} km2, {grid.n_cells} cells of shape {grid.shape}")

# %% The gauge of the Canut

# The discharge of the gauge, daily in m3/s, read from [data.discharge].
gauge = prepared.step.loaded["discharge"].records[0]
discharge = pd.Series(gauge.values, index=pd.DatetimeIndex(gauge.stamps))["1990":"2019"]
print(
    f"{gauge.station_id}: mean {discharge.mean() / (area_km2 * 1e6) * 86400 * 1000:.2f} mm/day over 1990-2019"
)
fig = hmp.figures.records(site, prepared.step.loaded, "discharge")
fig.savefig(FIGURES / "discharge_record.png")

# %% The five layers and their K

# K and Sy follow exp(-depth / 20 m), taken at the top of each layer.
top, botm = model.column.top, model.column.botm
tops = np.vstack([top, botm[:-1]])
layers = pd.DataFrame(
    {
        "thickness (m)": (tops - botm).mean(axis=1),
        "top depth (m)": (top - tops).mean(axis=1),
        "K (m/s)": model.K.mean(axis=1),
        "Sy": model.Sy.mean(axis=1),
    },
    index=pd.RangeIndex(1, len(botm) + 1, name="layer"),
)
print(layers.to_string(float_format="{:.3g}".format))

# %% Another recharge, solved in memory

solver, solver_options = hmp.solver_of(project)


def water_table_of(one: hmp.Model) -> np.ndarray:
    store = hmp.MemoryStore(precision="exact")
    hmp.read(hmp.solve(one, solver, solver_options, prepared.call), store)
    return store.fields["water_table_altitude"]


wt = water_table_of(model)
print(
    f"water table {float(np.nanmin(wt)):.1f} to {float(np.nanmax(wt)):.1f} m, recharge of the file"
)
wt = water_table_of(dataclasses.replace(model, recharge=0.5 * model.recharge))
print(f"water table {float(np.nanmin(wt)):.1f} to {float(np.nanmax(wt)):.1f} m, half the recharge")

# %% The run of project.toml

run = hmp.run(project)
print(run.name, run.status)
wt = run.field("water_table_altitude")
print(f"water table {float(wt.min()):.1f} to {float(wt.max()):.1f} m")
print(f"discharge at the outlet: {float(run.series('discharge').iloc[0]) * 86400:.0f} m3/day")
print("water balance error, %:", run.table("mass_balance")["percent_error"].round(4).tolist())

# %% Two figures asked from Python

fig = hmp.figures.section(
    run,
    variable="hydraulic_conductivity",
    scale="log",
    line=[[323775.0, 6779400.0], [323775.0, 6773850.0]],
)
fig.savefig(FIGURES / "conductivity_north_south.png")
fig = hmp.figures.map(
    run, variable="water_table_depth", overlays=["outline", "streams", "paths"], limits=[0.0, 10.0]
)
fig.savefig(FIGURES / "depth_and_pathlines.png")

# %% The travel times of the particles

table = hmp.figures.travel_time_table(run)
years = table["travel_time"].dropna() / (365.25 * 86400)
print(f"{len(years)} particles left the aquifer, median travel time {years.median():.2f} years")

# %% The files for QGIS

for path in sorted((run.path / "exports").iterdir()):
    print(path.name)
