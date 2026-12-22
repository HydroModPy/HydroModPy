"""Play project.toml one step at a time, read what each one built, then run the model with
three values of Sy, and compare the seepage and the discharge they give.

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
# South to north through the outlet, across the valley.
SECTION = [[389175.0, 6815000.0], [389175.0, 6826000.0]]

# %% The site and its records

project = hmp.config.load(HERE / "project.toml")
site = hmp.prepare(project, until="site").site
print(f"{site.name}: {site.shape[1]} x {site.shape[0]} cells of {site.dx:g} m, {site.crs}")
step = hmp.prepare(project, until="data").step
for kind in ("recharge", "runoff", "discharge"):
    record = step.loaded[kind].records[0]
    print(f"{kind} at {record.station_id}: {record.stamps.size} values in {record.unit}")

# %% The mesh and the Model, before the solve

prepared = hmp.prepare(project)
model, grid = prepared.model, prepared.grid
print(f"mesh {grid.shape}, aquifer {model.thickness:g} m thick, K {np.unique(model.K)} m/s")
print(
    f"recharge on the cells {model.recharge.shape}, January 2000: {model.recharge[0].mean():.3g} m/s"
)

# %% The run of project.toml

run = hmp.run(project)
head = run.field("water_table_altitude")
print(f"water table from {float(head.min()):.2f} to {float(head.max()):.2f} m")
q = run.series("discharge")
print(q.describe().round(4).to_string())
balance = run.table("mass_balance")
print(f"water balance error, largest: {balance['percent_error'].abs().max():.2e} %")
period = ("2001-01-01", "2002-12-31")  # 2000 is spin-up
print(f"NSE of the discharge on 2001-2002: {run.score(period=period):.3f}")

# %% The figures of the run, asked again from Python

hmp.figures.hydrograph(run, scale="log").savefig(SUMMARY / "hydrograph_log.png", dpi=150)
hmp.figures.network(run, show="frequency").savefig(SUMMARY / "seepage_frequency.png", dpi=150)
hmp.figures.map(
    run, "water_table_depth", time="2002-10-15", overlays=["seepage", "outline"]
).savefig(SUMMARY / "depth_2002-10-15.png", dpi=150)
hmp.figures.section(run, "water_table_altitude", time="2002-10-15", line=SECTION).savefig(
    SUMMARY / "section_2002-10-15.png", dpi=150
)

# %% One change by hand: two other values of Sy

# Sy sets how much water the aquifer stores for a metre of water table. With Sy = 0.001 the
# water table moves by metres in a month, so MODFLOW 6 needs four time steps per month to
# converge. That run takes about three minutes.
SY = {"small": (0.001, 4), "large": (0.3, 1)}
runs = {"0.05": run}
for label, (sy, substeps) in SY.items():
    changes = {"run.name": f"nancon_sy_{label}", "run.substeps": substeps}
    other = hmp.config.load(HERE / "project.toml", set=changes)
    changed = dataclasses.replace(hmp.prepare(other).model, Sy=np.full_like(model.Sy, sy))
    runs[str(sy)] = hmp.run(other, model=changed)

# %% The three runs side by side

# The months when the catchment seeps the least and the most, and the score of the discharge.
catchment = np.asarray(run.field("catchment_fraction").values) > 0
rows = []
for label, one in sorted(runs.items()):
    mask = one.field("seepage_mask")
    values = np.asarray(mask.values)
    if values.ndim == 3:
        values = values[:, 0]
    share = pd.Series(
        (values[:, catchment] > 0).mean(axis=1) * 100,
        index=pd.to_datetime(mask["time"].values) - pd.Timedelta("1 s"),  # a stamp ends its month
    )
    rows.append(
        {
            "Sy": label,
            "least (%)": round(share.min(), 1),
            "in": share.idxmin().strftime("%Y-%m"),
            "most (%)": round(share.max(), 1),
            "in ": share.idxmax().strftime("%Y-%m"),
            "NSE": round(one.score(period=period), 3),
            "NSE log": round(one.score(metric="nse_log", period=period), 3),
        }
    )
print(pd.DataFrame(rows).set_index("Sy").to_string())
