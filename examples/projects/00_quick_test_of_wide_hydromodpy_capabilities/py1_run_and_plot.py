"""Play project.toml one step at a time: prepare it, look at the site, the mesh and the Model,
try another K in memory, then keep the run of the file, read it and ask it two figures.

    python py1_run_and_plot.py
"""

# %% Setup

import dataclasses
from pathlib import Path

import numpy as np

import hydromodpy as hmp

HERE = Path(__file__).resolve().parent
FIGURES = HERE / "summary" / "figures"
FIGURES.mkdir(parents=True, exist_ok=True)
PROJECT = HERE / "project.toml"

# %% The project, prepared

project = hmp.config.load(PROJECT)
prepared = hmp.prepare(project)
site, grid, model = prepared.site, prepared.grid, prepared.model
print(f"site {site.name}: DEM {site.shape} at {site.dx:g} m, snapped outlet {site.outlet}")
print(f"mesh: {grid.n_cells} cells of shape {grid.shape}, {grid.crs}")
print(
    f"K {model.K[0, 0]:.1e} m/s, Sy {model.Sy[0, 0]}, Ss {model.Ss[0, 0]:.1e} 1/m, "
    f"recharge {model.recharge.mean() * 86400 * 1000:.2f} mm/day on average"
)
for well in model.wells:
    x, y = grid.centres[well.cell]
    print(
        f"well {well.name}: cell {well.cell} at ({x:.0f}, {y:.0f}), layer {well.layer}, "
        f"{-min(well.rate) * 86400:.0f} m3/day at the peak"
    )

# %% Another K, solved in memory

solver, solver_options = hmp.solver_of(project)


def mean_water_table(one: hmp.Model) -> float:
    store = hmp.MemoryStore(precision="exact")
    hmp.read(hmp.solve(one, solver, solver_options, prepared.call), store)
    return float(np.nanmean(store.fields["water_table_altitude"]))


print(f"mean water table, K of the file: {mean_water_table(model):.3f} m")
print(
    f"mean water table, K x 5: {mean_water_table(dataclasses.replace(model, K=5 * model.K)):.3f} m"
)

# %% The run of project.toml

run = hmp.run(project)
print(run.name, run.status)

# %% Read the run

head = run.field("head").isel(time=0)
print(f"head in January: {float(head.min()):.2f} to {float(head.max()):.2f} m")
print(run.series("discharge").round(4).to_string())
budget = run.table("budgets")
print(
    budget.pivot(index="timestep", columns=["zone_id", "term"], values="flux_out")
    .round(4)
    .to_string()
)
print("water balance error, %:", run.table("mass_balance")["percent_error"].round(4).tolist())

# %% Two figures asked from Python

fig = hmp.figures.map(
    run,
    variable="water_table_depth",
    time="2017-01-15",
    overlays=["outline", "streams", "wells", "seepage"],
    limits=[0.0, 10.0],
)
fig.savefig(FIGURES / "depth_wells_and_seepage.png")
fig = hmp.figures.section(
    run,
    variable="water_table_altitude",
    time="2017-09-15",
    line=[[152700.0, 6858862.5], [152700.0, 6856762.5]],
)
fig.savefig(FIGURES / "section_through_wells_september.png")

# %% The numbers behind the water budget figure

print(hmp.figures.water_budget_table(run).head(8).to_string())

# %% The files for QGIS

for path in sorted((run.path / "exports").iterdir()):
    print(path.name)
print(run.export("head", time="2017-07-15", format="geotiff"))
