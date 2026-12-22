"""Play project.toml one step at a time and read what it builds, as numbers and as files,
without drawing anything. The catchment, the DEM and the mesh are printed, the three layers the
solver reads are printed, the flow is solved, the model is kept as a run, and the files of the
run are opened again: the exports, the tables and the particle tracks. This is what a batch job
does on a machine with no screen.

    python py1_run.py
"""

# %% Setup

from pathlib import Path

import numpy as np

import hydromodpy as hmp

HERE = Path(__file__).resolve().parent
PROJECT = HERE / "project.toml"

# %% The site, the data and the mesh

project = hmp.config.load(PROJECT)
site = hmp.prepare(project, until="site").site
catchment = site.polygons["watershed"]
print(
    f"site {site.name}: {site.shape[1]} x {site.shape[0]} cells of {site.dx:g} m, outlet {site.outlet}, catchment {catchment.area / 1e6:.1f} km2"
)

step = hmp.prepare(project, until="data").step
dem = step.loaded["dem"].rasters[0]
print(
    f"dem: {dem.shape[0]} x {dem.shape[1]} pixels of {dem.dx:g} m, from {dem.values.min():.0f} to {dem.values.max():.0f} m"
)

# %% The Model: the three layers the solver reads

prepared = hmp.prepare(project)
model, grid = prepared.model, prepared.grid
print(
    f"mesh {grid.shape}, aquifer {model.thickness:g} m thick, K {np.unique(model.K)} m/s, Sy {np.unique(model.Sy)}"
)
tops = np.vstack([model.column.top, model.column.botm[:-1]])
for lay in range(model.column.botm.shape[0]):
    thick = (tops[lay] - model.column.botm[lay]).mean()
    print(f"layer {lay + 1}: base {model.column.botm[lay].mean():.2f} m, thickness {thick:.2f} m")

# %% The run: solve, then read the water table

run = hmp.run(project)
print(
    run.path.name,
    run.status,
    "figures:",
    len(list((run.path / "figures").glob("*"))) if (run.path / "figures").is_dir() else 0,
)
head = run.field("water_table_altitude").values  # (time, face)
ground = run.field("ground_altitude").values
inside = run.field("catchment_fraction").values > 0
seep = (run.field("seepage_mask").values > 0)[0]
print(f"water table from {head.min():.1f} to {head.max():.1f} m")
print(
    f"mean depth over the catchment {(ground[inside] - head[0][inside]).mean():.1f} m, seepage in {seep[inside].mean() * 100:.1f} % of its cells"
)
q = run.series("discharge")
print(f"discharge at the outlet: {float(q.iloc[-1]) * 86400:.0f} m3/day")
print(f"water balance error: {run.table('mass_balance')['percent_error'].abs().max():.2e} %")

# %% The exports of the run

# The [[export]] blocks of project.toml wrote these files when the run was sealed. Every one
# opens in QGIS or a spreadsheet.
for path in sorted((run.path / "exports").rglob("*")):
    if path.is_file():
        print(path.relative_to(run.path))

# %% The tables of the run, read back without solving

print(run.tables())
budget = run.table("budgets")
flow = budget[(budget["flux_in"] != 0) | (budget["flux_out"] != 0)][["term", "flux_in", "flux_out"]]
flow[["flux_in", "flux_out"]] *= 86400.0
print(flow.to_string(index=False), "(m3/day)")

# %% The particle tracks

# One row per particle, with the time its water needs to go from the cell where it entered to
# where it leaves the aquifer.
tracks = hmp.figures.residence_times_table(run)
left = tracks[~tracks["still_in_aquifer"] & tracks["travel_time"].notna()]
years = np.sort(left["travel_time"].to_numpy()) / (365.25 * 86400.0)
print(
    f"{len(years)} particles, median travel time {np.median(years):.1f} years, mean {years.mean():.1f} years, 90 % leave within {np.quantile(years, 0.9):.0f} years"
)

# %% Any field, read again from the store

depth = run.field("water_table_depth").values.reshape(-1)
print(f"water-table depth: mean {np.nanmean(depth[inside]):.2f} m over {int(inside.sum())} cells")
