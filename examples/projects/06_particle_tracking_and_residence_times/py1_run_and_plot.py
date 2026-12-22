"""Play project.toml one step at a time, look at the ten layers and the K the solver reads in
each, then run the model with its particles and read the travel times of the water.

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
# North to south over the two summits of the box.
SECTION = [[600300.0, 6195600.0], [600300.0, 6190800.0]]
YEAR = 365.25 * 86400.0

# %% The site, the mesh and the Model

project = hmp.config.load(HERE / "project.toml")
site = hmp.prepare(project, until="site").site
print(f"{site.name}: {site.shape[1]} x {site.shape[0]} cells of {site.dx:g} m, {site.crs}")
prepared = hmp.prepare(project)
model, grid = prepared.model, prepared.grid
print(f"mesh {grid.shape}, {model.K.shape[0]} layers, recharge {model.recharge.ravel()[0]:.3g} m/s")

# The base is flat at 1000 m, so the aquifer is thin under the valleys and thick under the
# crests, and K falls as exp(-depth / 50 m). Each value below is the mean over the cells.
ground = np.asarray(model.column.top)
bases = np.asarray(model.column.botm)
tops = np.vstack([ground[None, :], bases[:-1]])
layers = pd.DataFrame(
    {
        "thickness (m)": (tops - bases).mean(axis=1),
        "base depth (m)": (ground - bases).mean(axis=1),
        "K (m/s)": model.K.mean(axis=1),
    },
    index=pd.RangeIndex(1, model.K.shape[0] + 1, name="layer"),
)
print(layers.to_string(float_format="{:.3g}".format))

# %% The run of project.toml, with its particles

run = hmp.run(project)
head = np.asarray(run.field("water_table_altitude").values).ravel()
ground = np.asarray(run.field("ground_altitude").values).ravel()
print(
    f"water table from {head.min():.1f} to {head.max():.1f} m, mean depth {(ground - head).mean():.1f} m"
)
seep = np.asarray(run.field("seepage_mask").values)
print(f"seepage in {float((seep > 0).mean() * 100):.1f} % of the cells of the box")
q = run.series("discharge")
print(f"discharge at the outlet: {float(q.iloc[0]) * 86400:.0f} m3/day")
balance = run.table("mass_balance")
print(f"water balance error: {balance['percent_error'].abs().max():.2e} %")

# %% The figures of the run, asked again from Python

hmp.figures.map(
    run, "water_table_depth", overlays=["seepage", "outline"], limits=[0.0, 100.0], line=SECTION
).savefig(SUMMARY / "depth_and_section.png", dpi=150)
hmp.figures.section(run, "water_table_altitude", line=SECTION).savefig(
    SUMMARY / "section_north_south.png", dpi=150
)
hmp.figures.particle_tracks(run).savefig(SUMMARY / "particle_tracks.png", dpi=150)
hmp.figures.travel_time(run, limits=[1.0, 1000.0]).savefig(SUMMARY / "travel_time.png", dpi=150)
hmp.figures.residence_times(run).savefig(SUMMARY / "residence_times.png", dpi=150)

# %% The travel times

# One row per particle, with the time from its release to where it leaves the aquifer.
table = hmp.figures.residence_times_table(run)
years = np.sort(table["travel_time"].dropna().to_numpy() / YEAR)
print(
    f"{len(years)} particles, median travel time {np.median(years):.1f} years, "
    f"mean {years.mean():.1f} years, 90 % leave within {np.quantile(years, 0.9):.0f} years, "
    f"{int(table['still_in_aquifer'].sum())} still in the aquifer at the end"
)

# %% One change by hand: a K that does not fall with depth

# The exponential profile makes the deep paths under the crests slow. A constant K at the
# surface value shortens every travel time.
flat = dataclasses.replace(model, K=np.full_like(model.K, model.params["K"]["catchment"]))
even = hmp.run(project, model=flat)
other = hmp.figures.residence_times_table(even)
flat_years = np.sort(other["travel_time"].dropna().to_numpy() / YEAR)
print(
    f"with a constant K: median {np.median(flat_years):.1f} years, "
    f"90 % within {np.quantile(flat_years, 0.9):.0f} years, longest {flat_years.max():.0f} years"
)
