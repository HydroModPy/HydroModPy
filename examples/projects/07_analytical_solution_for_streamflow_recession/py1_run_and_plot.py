"""Play project.toml one step at a time, read the run: the water table along the hillslope at
five days, and the discharge of the falling limb set against the late-time solution of the
non-linear Boussinesq equation.

    python py1_run_and_plot.py
"""

# %% Setup

import dataclasses
from pathlib import Path

import numpy as np

import hydromodpy as hmp

HERE = Path(__file__).resolve().parent
SUMMARY = HERE / "summary" / "figures"
SUMMARY.mkdir(parents=True, exist_ok=True)
# The one row of cells, from the stream at x = 0 to the closed edge at x = 1000 m.
LINE = [[0.0, 10.0], [1000.0, 10.0]]
DAY = 86400.0

# %% The domain and the Model

project = hmp.config.load(HERE / "project.toml")
prepared = hmp.prepare(project)
model, grid = prepared.model, prepared.grid
print(f"mesh {grid.shape}, K {float(model.K.mean()) * DAY:.3f} m/day, Sy {float(model.Sy.mean())}")
print(f"aquifer {float(model.column.top.mean() - model.column.botm.mean()):.0f} m thick")
print(
    f"recharge: {model.recharge.shape[0]} days, {model.recharge.max() * DAY * 1000:.2f} mm/day on the pulse"
)

# %% The run of project.toml

run = hmp.run(project)
head = run.field("head").values[:, 0, :]
for day in (0, 30, 90, 500, len(head) - 1):
    print(
        f"day {day:3d}: water table {head[day, 0]:6.2f} m at the stream cell, {head[day].max():6.2f} m at the top"
    )
balance = run.table("mass_balance")
print(f"water balance error, largest: {balance['percent_error'].abs().max():.4f} %")

# %% The figures, asked again from Python

for day in (30, 90, 300):
    hmp.figures.section(run, "water_table_altitude", time=day, line=LINE).savefig(
        SUMMARY / f"section_day_{day}.png", dpi=150
    )
hmp.figures.recession(run, outflow="constant_head", skip=90, sides=1).savefig(
    SUMMARY / "recession.png", dpi=150
)

# %% The falling limb against the late-time solution

# The stream is a fixed head, not a drain, so its flow is the budget term read by the recession
# table as constant_head. After the pulse the discharge falls as -dQ/dt = a Q^b. The late-time
# solution of Boussinesq (1904) gives b = 3/2 and
#     a = 4.804 K^(1/2) L / (Sy A^(3/2))
# for an aquifer of area A drained through a stream of length L, with K in m/day and the
# drainable porosity equal to Sy. Here the solution is written per metre of stream drained
# from both banks, so q is twice the flow of the strip divided by its width, L = 1 m and
# A = 2 x 1000 m2. The first 90 days are left out, so the pulse has finished acting.
table = hmp.figures.recession_table(run, outflow="constant_head", skip=90)
length, width = np.ptp(grid.vertices, axis=0)
sim = table[table["source"] == "simulated"]
q = 2.0 * sim["discharge"].to_numpy() * DAY / width
r = 2.0 * sim["recession_rate"].to_numpy() * DAY * DAY / width
k_day = float(model.K.mean()) * DAY
sy = float(model.Sy.mean())
a = 4.804 * k_day**0.5 * 1.0 / (sy * (2.0 * length) ** 1.5)
line = a * q**1.5
slope, _ = np.polyfit(np.log10(q), np.log10(r), 1)
residual = np.log10(r) - np.log10(line)
print(f"a = {a:.3e} m^-3/2 day^-1/2 for the solution, {len(q)} falling days after day 90")
print(f"fitted exponent b = {slope:.3f} (solution: 1.5)")
print(
    f"log10 of the simulated rate minus the solution: mean {residual.mean():+.4f}, that is "
    f"{(10 ** residual.mean() - 1) * 100:+.1f} %, largest {np.abs(residual).max():.4f}"
)

# %% One change by hand: twice the conductivity

# K sets the slope of the falling limb: with twice the K the aquifer empties twice as fast.
fast = hmp.run(project, model=dataclasses.replace(model, K=2.0 * model.K))
other = fast.field("head").values[:, 0, :]
print(
    f"day 500, K and 2K: water table at the top {head[500].max():.2f} m and {other[500].max():.2f} m"
)
