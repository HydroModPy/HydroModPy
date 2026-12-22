"""Play project.toml one step at a time: the whole DEM as the domain, the recharge map, the ten
layers and their bands of K. Then solve in memory, try two other inputs by hand, and say how
the water table answers. The run kept is the run of project.toml.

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
active = (model.column.idomain > 0).any(axis=0)
print(
    f"the whole DEM {site.shape} at {site.dx:g} m is the domain: "
    f"{grid.n_cells} cells, {int(active.sum())} active"
)
recharge = model.recharge
print(
    f"recharge from {recharge.min() * 86400 * 1000:.2f} to {recharge.max() * 86400 * 1000:.2f} mm/day"
)

# %% The ten layers and their bands of K

top, botm = model.column.top[active], model.column.botm[:, active]
tops = np.vstack([top, botm[:-1]])
k = model.K[:, active]
layers = pd.DataFrame(
    {
        "thickness (m)": (tops - botm).mean(axis=1),
        "base depth (m)": (top - botm).mean(axis=1),
        "K 1e-5 (%)": np.isclose(k, 1e-5).mean(axis=1) * 100,
        "K 1e-7 (%)": np.isclose(k, 1e-7).mean(axis=1) * 100,
        "K 1e-8 (%)": np.isclose(k, 1e-8).mean(axis=1) * 100,
    },
    index=pd.RangeIndex(1, len(botm) + 1, name="layer"),
)
print(layers.round(1).to_string())

# %% Solve, then two other inputs in memory

solver, solver_options = hmp.solver_of(project)


def water_table_and_discharge(one: hmp.Model) -> tuple[float, float]:
    store = hmp.MemoryStore(precision="exact")
    hmp.read(hmp.solve(one, solver, solver_options, prepared.call), store)
    wt = store.fields["water_table_altitude"]
    budgets = store.tables["budgets"]
    drain = budgets[(budgets.zone_id == "catchment") & (budgets.term == "budget_drain")]
    return float(np.nanmean(wt)), float(drain.flux_out.sum()) * 86400


print("project.toml:", water_table_and_discharge(model))
mean = float(recharge.mean())
print(
    f"{mean * 86400 * 1000:.2f} mm/day everywhere:",
    water_table_and_discharge(dataclasses.replace(model, recharge=np.full_like(recharge, mean))),
)
print(
    "one K:", water_table_and_discharge(dataclasses.replace(model, K=np.full_like(model.K, 1e-5)))
)

# %% The run of project.toml

run = hmp.run(project)
print(run.name, run.status)
head = run.field("head")
print(
    f"water table {float(run.field('water_table_altitude').min()):.1f} to {float(run.field('water_table_altitude').max()):.1f} m"
)
print(f"drain flow of the largest basin: {float(run.series('discharge').iloc[0]) * 86400:.0f} m3/day")
print("water balance error, %:", run.table("mass_balance")["percent_error"].round(4).tolist())

# %% One more figure, asked from Python

# The water table from north to south through the middle of the relief.
fig = hmp.figures.section(
    run, variable="water_table_altitude", line=[[142537.0, 6849100.0], [142537.0, 6844900.0]]
)
fig.savefig(FIGURES / "section_north_south.png")

# %% The files for QGIS

for path in sorted((run.path / "exports").iterdir()):
    print(path.name)
