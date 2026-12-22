"""Play project.toml one step at a time on the Urse catchment. The recharge comes from a grid
that the land surface model PyHELP computed, so the script first reads that grid with the annex
`hydromodpy_annex.pyhelp` (daily, monthly, yearly totals), then the site, the mesh and the
recharge on each cell. It solves with the K of the file, then ten times smaller and larger.

    python py1_run_and_plot.py
"""

# %% Setup

from pathlib import Path

import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

import hydromodpy as hmp
from hydromodpy_annex import pyhelp

HERE = Path(__file__).resolve().parent
PROJECT = HERE / "project.toml"
FIGURES = HERE / "summary" / "figures"
FIGURES.mkdir(parents=True, exist_ok=True)
K_FILE = 3.11338e-6  # the K of project.toml, in m/s
SECONDS_PER_YEAR = 365 * 86400
LINE = [[2795210.0, 1133790.0], [2798885.0, 1133790.0]]  # the section, west to east
OVER = ["outline", "streams", "seepage"]

# %% The recharge that PyHELP computed

# [data.recharge] reads ../../data/recharge/recharge_pyhelp_urse.nc, the file that
# `pyhelp.write_recharge` wrote after `pyhelp.run` ran the HELP column model on every cell of
# the catchment. The grid holds the daily percolation below the root zone, in mm/day, over
# 2021-2023. PyHELP ran with one rain series and one soil, so every cell holds the same series.
project = hmp.config.load(PROJECT)
step = hmp.prepare(project, until="data").step
field = step.loaded["recharge"].fields[0]
grid = field["recharge"]
daily = grid.mean(["y", "x"]).to_series()
print(f"{grid.sizes['x']} x {grid.sizes['y']} cells of 250 m, {grid.sizes['time']} days, in mm/day")
print(pyhelp.yearly(field)["recharge"].mean(["y", "x"]).to_series().round(0).to_string())

# The groundwater model is steady, so it keeps only the mean of this series. The daily series
# and its monthly totals, as the annex reads them.
fig, (top, bottom) = plt.subplots(2, 1, figsize=(8, 5), sharex=True)
top.plot(daily.index, daily.to_numpy(), color="navy", lw=0.8)
top.set_ylabel("Recharge (mm/day)")
monthly = pyhelp.monthly(field)["recharge"].mean(["y", "x"]).to_series()
bottom.bar(monthly.index, monthly.to_numpy(), width=25, color="dodgerblue")
bottom.set_ylabel("Recharge (mm/month)")
for ax in (top, bottom):
    ax.grid(alpha=0.3)
fig.suptitle("Recharge computed by PyHELP over the Urse catchment")
fig.savefig(FIGURES / "pyhelp_recharge.png", dpi=150, bbox_inches="tight")

# %% The site, the mesh and the Model

site = hmp.prepare(project, until="site").site
prepared = hmp.prepare(project)
model, mesh = prepared.model, prepared.grid
print(f"site {site.name}: {site.shape[1]} x {site.shape[0]} cells of {site.dx:g} m, CRS {site.crs}")
print(f"mesh {mesh.shape}, aquifer {model.thickness:g} m thick, K {np.unique(model.K)} m/s")
rate = model.recharge[0] * SECONDS_PER_YEAR * 1000.0  # mm/year on the cells
print(
    f"recharge on {rate.size} cells: {rate.min():.0f} to {rate.max():.0f} mm/yr, mean {rate.mean():.1f}"
)

# %% The run of project.toml, then two more values of K

# The seepage cells the water table sustains are as long or as short as K / recharge says. The
# drain conductance follows K, so a new K rebuilds the Model: the change goes through the
# project, not through the Model alone.


def describe(k: float) -> dict:
    keys = {"run.name": f"urse_k_{k:.3g}", "model.K": f"{k} m/s"}
    run = hmp.run(hmp.config.load(PROJECT, set=keys))
    head = run.field("water_table_altitude").values.reshape(-1)
    inside = run.field("catchment_fraction").values > 0
    seep = (run.field("seepage_mask").values > 0).reshape(-1)
    q = run.series("discharge")
    return {
        "K (m/s)": k,
        "K / R": k / model.recharge[0].mean(),
        "depth (m)": (run.field("ground_altitude").values - head)[inside].mean(),
        "seepage (%)": seep[inside].mean() * 100,
        "discharge (m3/day)": float(q.iloc[-1]) * 86400.0,
    }


sweep = pd.DataFrame([describe(K_FILE / 10), describe(K_FILE), describe(K_FILE * 10)])
sweep = sweep.set_index("K / R").sort_index()
print(sweep.to_string(float_format="{:.4g}".format))

fig, ax = plt.subplots(figsize=(6, 4))
ax.semilogx(sweep.index, sweep["seepage (%)"], "o-", color="navy", lw=2)
ax.set(xlabel="K / recharge", ylabel="Seepage cells (%)", title="The seepage follows K / recharge")
ax.grid(alpha=0.3, which="both")
fig.savefig(FIGURES / "seepage_against_k_over_recharge.png", dpi=150, bbox_inches="tight")

# %% The run of project.toml: figures and exports

run = hmp.run(project)
print(run.path.name, run.status)
for folder in ("figures", "exports"):
    for path in sorted((run.path / folder).rglob("*")):
        if path.is_file():
            print(path.relative_to(run.path))

# %% Two more figures, asked from Python, drawn from the sealed run

maps = {
    "depth_and_network": hmp.figures.map(
        run, "water_table_depth", overlays=OVER, limits=[0.0, 60.0]
    ),
    "section_west_east": hmp.figures.section(run, "water_table_altitude", line=LINE),
}
for name, figure in maps.items():
    figure.savefig(FIGURES / f"{name}.png", dpi=150)
print(FIGURES)
