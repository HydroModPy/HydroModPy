"""Play project.toml one step at a time: the synthetic site, the six layers of the Model, the
water table against the Dupuit parabola. Then a run, its water budget, and the travel times of
the particles against the exponential law of a well-mixed store, and a run with half the
recharge to show the times follow tau = V / Q.

    python py1_run_and_plot.py
"""

# %% Setup

import dataclasses
from pathlib import Path

import numpy as np

import hydromodpy as hmp

HERE = Path(__file__).resolve().parent
PROJECT = HERE / "project.toml"
FIGURES = HERE / "summary" / "figures"
FIGURES.mkdir(parents=True, exist_ok=True)
LINE = [[0.0, 10.0], [1000.0, 10.0]]  # the section, west to east along the middle
LENGTH, STREAM = 1000.0, 5.0  # m, the stream-to-divide length and the fixed head
K, RECHARGE, POROSITY = 15.0 / 86400.0, 1.0e-3 / 86400.0, 0.1  # 15 m/day, 1 mm/day, -

# %% The synthetic site and the mesh

project = hmp.config.load(PROJECT)
site = hmp.prepare(project, until="site").site
print(f"site: {site.shape[1]} x {site.shape[0]} cells of {site.dx:g} m, CRS {site.crs}")

# %% The Model: the six layers the solver reads

prepared = hmp.prepare(project)
model, grid = prepared.model, prepared.grid
tops = np.vstack([model.column.top, model.column.botm[:-1]])
for lay in range(model.column.botm.shape[0]):
    print(
        f"layer {lay + 1}: top {tops[lay].mean():.3g} m, base {model.column.botm[lay].mean():.3g} m, K {model.K[lay].mean():.3g} m/s"
    )
print(f"recharge on the cells: {model.recharge[0].mean():.3g} m/s, drain conductance follows K")

# %% The run of project.toml, and the water table against Dupuit

run = hmp.run(project)
print(run.path.name, run.status)
head = run.field("water_table_altitude").values.reshape(grid.shape).mean(axis=0)
x = (np.arange(grid.shape[1]) + 0.5) * site.dx  # the two rows carry the same flow
print(f"water table from {head.min():.2f} m at the stream to {head.max():.2f} m at the divide")
# For a flat aquifer under a uniform recharge R with a fixed head h0 at x = 0 and a closed
# end at x = L, the Dupuit equation gives h(x)^2 = h0^2 + R x (2 L - x) / K.
parabola = np.sqrt(STREAM**2 + RECHARGE * x * (2.0 * LENGTH - x) / K)
gap = np.abs(parabola - head).max()
print(f"Dupuit parabola: {parabola.max():.2f} m at the divide, largest gap {gap:.2f} m")

# %% The water budget

# The recharge enters and leaves through the stream, the fixed head on the west edge. It
# falls on 99 columns of two cells, the column of the stream takes none, so Dupuit's R L is
# 1 % too large.
budget = run.table("budgets")
flow = budget[(budget["flux_in"] != 0) | (budget["flux_out"] != 0)][["term", "flux_in", "flux_out"]]
flow[["flux_in", "flux_out"]] *= 86400.0
print(flow.to_string(index=False), "(m3/day)")
print(f"water balance error: {run.table('mass_balance')['percent_error'].abs().max():.2e} %")

# %% One change by hand: half the recharge

# tau = V / Q of a well-mixed store, so the travel times grow when R falls, and by less than
# twice because the water table, hence V, falls too.
half = hmp.config.load(PROJECT, set={"run.name": "hillslope_example_08_half_recharge"})
half_model = hmp.prepare(half).model
run_half = hmp.run(half, model=dataclasses.replace(half_model, recharge=half_model.recharge / 2.0))

# %% The travel times against the exponential law of a well-mixed store

# A store of volume V that gets a flow Q empties as exp(-t / tau) with tau = V / Q. For the
# aquifer, tau = n * mean saturated thickness / R, with n the porosity and R the recharge.


def travel_years(one) -> np.ndarray:
    table = hmp.figures.residence_times_table(one)
    left = table[~table["still_in_aquifer"] & table["travel_time"].notna()]
    return np.sort(left["travel_time"].to_numpy()) / (365.25 * 86400.0)


years = travel_years(run)
mean, median, slowest = years.mean(), np.median(years), years.max()
tau = POROSITY * head.mean() / (RECHARGE * 365.25 * 86400.0)
print(
    f"{len(years)} particles, mean {mean:.2f} yr, median {median:.2f} yr, slowest {slowest:.1f} yr"
)
print(f"tau n h / R: {tau:.2f} yr, median/mean {median / mean:.3f} (law {np.log(2.0):.3f})")
print(f"half the recharge: mean travel time {travel_years(run_half).mean():.2f} yr")

# %% The figures of the run, asked again from Python

# The run already drew them, and they are drawn again from the sealed run: nothing is solved.
# residence_times sets the share of the particles still in the aquifer after a time t against the
# exponential law, each particle weighted by the recharge it stands for.
for name, figure in (
    ("section_west_east", hmp.figures.section(run, "water_table_altitude", line=LINE)),
    ("residence_times", hmp.figures.residence_times(run)),
):
    figure.savefig(FIGURES / f"{name}.png", dpi=150)
print(FIGURES)
