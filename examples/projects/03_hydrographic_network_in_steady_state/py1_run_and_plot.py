"""Play project.toml and change K from 1e-8 to 1e-3 m/s, to see how the network that the water
table feeds grows and shrinks. Each K is solved in memory, in a few seconds, and only the share
of the catchment that seeps is kept. Three values are then kept as runs, and HydroModPy draws
their seepage cells under the mapped streams and their water table.

    python py1_run_and_plot.py
"""

# %% Setup

import dataclasses
from pathlib import Path

import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import shapely

import hydromodpy as hmp

HERE = Path(__file__).resolve().parent
FIGURES = HERE / "summary" / "figures"
FIGURES.mkdir(parents=True, exist_ok=True)
PROJECT = HERE / "project.toml"
SECTION = [[323775.0, 6779400.0], [323775.0, 6773850.0]]

# %% The project, prepared

project = hmp.config.load(PROJECT)
prepared = hmp.prepare(project)
site, grid, model = prepared.site, prepared.grid, prepared.model
print(f"site {site.name}: {site.polygons['watershed'].area / 1e6:.1f} km2, {grid.n_cells} cells")

# %% Which cells are in the catchment

polygon = site.polygons["watershed"]
inside = shapely.contains_xy(polygon, grid.centres[:, 0], grid.centres[:, 1])
print(f"{int(inside.sum())} cells in the catchment")

# %% Ten values of K, solved in memory

solver, solver_options = hmp.solver_of(project)
ground = model.column.top


def sweep(k: float) -> dict:
    one = dataclasses.replace(model, K=np.full_like(model.K, k))
    store = hmp.MemoryStore(precision="exact")
    hmp.read(hmp.solve(one, solver, solver_options, prepared.call), store)
    wt = store.fields["water_table_altitude"][0]
    budgets = store.tables["budgets"]
    drain = budgets[(budgets.zone_id == "catchment") & (budgets.term == "budget_drain")]
    return {
        "K (m/s)": k,
        "seepage (% of the catchment)": float((wt >= ground)[inside].mean() * 100),
        "water-table depth (m)": float((ground - np.minimum(wt, ground))[inside].mean()),
        "discharge (m3/day)": float(drain.flux_out.sum()) * 86400,
    }


sweep_table = pd.DataFrame([sweep(k) for k in np.geomspace(1e-8, 1e-3, 10)]).set_index("K (m/s)")
print(sweep_table.to_string(float_format="{:.3g}".format))

# Under 1e-7 m/s the aquifer cannot carry the recharge and the whole catchment seeps.
# At 1e-3 m/s it carries it all under the ground, and no cell seeps.
fig, ax = plt.subplots(figsize=(5, 4))
ax.plot(sweep_table.index, sweep_table["seepage (% of the catchment)"], "o-", color="k")
ax.set_xscale("log")
ax.set_xlabel("K (m/s)")
ax.set_ylabel("seepage (% of the catchment)")
ax.grid(alpha=0.3)
fig.savefig(FIGURES / "seepage_against_k.png", dpi=150, bbox_inches="tight")

# %% Three values kept as runs

# Each run writes the figures and the files of project.toml. The middle one is the K of the
# file and no key is set, so its run is the run of project.toml itself.
runs = {}
for label, k in (("low", "4.6e-7 m/s"), ("file", None), ("high", "2.8e-4 m/s")):
    changes = {} if k is None else {"run.name": f"canut_k_{label}", "model.K": k}
    runs[label] = hmp.run(hmp.config.load(PROJECT, set=changes))
    print(runs[label].name, runs[label].status)

# %% The seepage network and the water table of each run

for label, one in runs.items():
    parameters = one.table("parameters")
    print(one.name, parameters[parameters.param_name == "K"]["value"].tolist(), "m/s")
    fig = hmp.figures.network(one, show="flowing", overlays=["relief", "streams", "outline"])
    fig.savefig(FIGURES / f"seepage_network_{label}.png")
    fig = hmp.figures.section(one, variable="water_table_altitude", line=SECTION)
    fig.savefig(FIGURES / f"section_{label}.png")

# %% The files for QGIS

for path in sorted((runs["file"].path / "exports").iterdir()):
    print(path.name)
