"""Play project.toml one step at a time, look at what each step built, then read the run:
the simulated head at the piezometer next to the measured one, and the same comparison on a
model whose two zones of K are replaced by their mean.

    python py1_run_and_plot.py
"""

# %% Setup

import dataclasses
from pathlib import Path

import numpy as np
import pandas as pd

import hydromodpy as hmp

HERE = Path(__file__).resolve().parent
SUMMARY = HERE / "summary" / "figures"
SUMMARY.mkdir(parents=True, exist_ok=True)
SEA_LEVEL = HERE / "../../data/oceanic/oceanic_custom_GOUVILLE_20160101_20161231_D.csv"
# West to east along the strip, through the piezometer.
LINE = [[363010.0, 6897112.7], [366330.0, 6897112.7]]

# %% The site and its records

project = hmp.config.load(HERE / "project.toml")
site = hmp.prepare(project, until="site").site
print(f"{site.name}: {site.shape[1]} x {site.shape[0]} cells of {site.dx:g} m, {site.crs}")
step = hmp.prepare(project, until="data").step
recharge = step.loaded["recharge"].records[0]
measured = step.loaded["groundwater_level"].records[0]
sea = pd.read_csv(SEA_LEVEL, parse_dates=["datetime"]).set_index("datetime")["value"]
print(
    f"recharge: {recharge.values.sum():.0f} mm over 2016, mean {recharge.values.mean():.2f} mm/day"
)
print(f"sea level: {sea.min():.2f} to {sea.max():.2f} m, mean {sea.mean():.3f} m")
print(f"piezometer: {measured.values.min():.2f} to {measured.values.max():.2f} m")

# %% The Model: the two zones, the sea cells, the drains

prepared = hmp.prepare(project)
model = prepared.model
print(f"declared K per zone: {model.params['K']} m/s, Sy per zone: {model.params['Sy']}")
ocean = next(b for b in model.boundaries if b.name == "ocean")
drain = next(b for b in model.boundaries if type(b).__name__ == "Drain")
print(f"{ocean.cells.size} sea cells and {drain.cells.size} drain cells")
print(f"sea level on 1 January {ocean.head[0, 0]:.3f} m, on 2 January {ocean.head[1, 0]:.3f} m")

# %% The run of project.toml

run = hmp.run(project)
head = run.field("head")
print(f"head from {float(head.min()):.2f} to {float(head.max()):.2f} m")
balance = run.table("mass_balance")
print(f"water balance error, largest: {balance['percent_error'].abs().max():.3f} %")

# %% The piezometer, simulated and measured

# A period is stamped at its end, so the head of 1 January is read on 2 January.
observed = pd.Series(measured.values, index=pd.to_datetime(measured.stamps), name="measured")


def at_the_piezometer(one) -> pd.Series:
    simulated = one.series("groundwater_level", station="GOUVILLE_F4")
    simulated.index = simulated.index.tz_localize(None) - pd.Timedelta(days=1)
    return simulated.rename("simulated")


pair = pd.DataFrame({"measured": observed, "simulated": at_the_piezometer(run)}).dropna()
gap = pair["simulated"] - pair["measured"]
print(
    f"mean gap {gap.mean():+.3f} m, RMSE {np.sqrt((gap**2).mean()):.3f} m, "
    f"correlation {pair.corr().iloc[0, 1]:.3f} over {len(pair)} days"
)
hmp.figures.series(run, "groundwater_level", station="GOUVILLE_F4").savefig(
    SUMMARY / "piezometer.png", dpi=150
)

# %% Two more figures, asked from Python

hmp.figures.map(run, "seepage_mask", time="2016-03-15", overlays=["stations"]).savefig(
    SUMMARY / "seepage_march.png", dpi=150
)
hmp.figures.section(run, "water_table_altitude", time="2016-01-15", line=LINE).savefig(
    SUMMARY / "section_january.png", dpi=150
)

# %% One change by hand: one K for the whole strip

# The zones say the shore is five times less conductive than the inland. A model with the mean
# K everywhere says what the two zones buy at the piezometer.
flat = dataclasses.replace(model, K=np.full_like(model.K, float(np.mean(model.K))))
even = hmp.run(project, model=flat)
for label, one in (("two zones", run), ("mean K", even)):
    pair = pd.DataFrame({"measured": observed, "simulated": at_the_piezometer(one)}).dropna()
    gap = pair["simulated"] - pair["measured"]
    print(f"{label}: mean gap {gap.mean():+.3f} m, RMSE {np.sqrt((gap**2).mean()):.3f} m")

# %% The numbers behind the budget figure

budget = run.table("budgets")
budget = budget[budget["zone_id"] == "domain"]
print(budget.groupby("term")[["flux_in", "flux_out"]].mean().round(6).to_string())
