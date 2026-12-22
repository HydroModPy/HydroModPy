"""Play project.toml one step at a time on the Kervidy catchment at Naizin, and read the run
week by week: the forcing of the drought year, the ten layers the solver reads, the water table,
the seepage and the discharge, the nitrate that the seepage cells bring to the streams, and the
travel times of the particles. A run takes about 45 minutes the first time.

    python py1_run_and_plot.py
"""

# %% Setup

from pathlib import Path

import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

import hydromodpy as hmp

HERE = Path(__file__).resolve().parent
PROJECT = HERE / "project.toml"
FIGURES = HERE / "summary" / "figures"
FIGURES.mkdir(parents=True, exist_ok=True)

# %% The site, the records and the mesh

project = hmp.config.load(PROJECT)
site = hmp.prepare(project, until="site").site
print(f"site {site.name}: {site.shape[1]} x {site.shape[0]} cells of {site.dx:g} m, CRS {site.crs}")
step = hmp.prepare(project, until="data").step
for kind in ("discharge", "runoff"):
    record = step.loaded[kind].records[0]
    print(f"{kind} at {record.station_id}: {record.stamps.size} values in {record.unit}")

# %% The Model: the ten layers the solver reads

prepared = hmp.prepare(project)
model, grid = prepared.model, prepared.grid
tops = np.vstack([model.column.top, model.column.botm[:-1]])
for lay in range(model.column.botm.shape[0]):
    thick = (tops[lay] - model.column.botm[lay]).mean()
    print(
        f"layer {lay + 1}: {thick:.2f} m, K {model.K[lay].mean():.3g}, Sy {model.Sy[lay].mean():.4g}"
    )
rain = model.recharge.mean(axis=1) * 86400.0 * 1000.0  # mm/day, one value per week
print(f"recharge: steady first week {rain[0]:.2f} mm/day, then up to {rain[1:].max():.2f} mm/day")

# %% The run (about 45 minutes the first time, then it is read back)

run = hmp.run(project)
print(run.path.name, run.status)
head = run.field("water_table_altitude")
print(f"water table from {float(head.min()):.1f} to {float(head.max()):.1f} m")
q = run.series("discharge")
print(q.describe().round(5).to_string(), "(m3/s)")
print(f"NSE of the log discharge against the gauge: {run.score('discharge', 'nse_log'):.3f}")
print(
    f"water balance error, largest: {run.table('mass_balance')['percent_error'].abs().max():.2e} %"
)

# %% Week by week: depth, seepage and discharge over the catchment

inside = run.field("catchment_fraction").values > 0
weeks = pd.to_datetime(run.field("water_table_depth")["time"].values)
depth = run.field("water_table_depth").values[:, inside]
seep = (run.field("seepage_mask").values[:, inside] > 0).mean(axis=1) * 100
water = pd.DataFrame(
    {"depth (m)": depth.mean(axis=1), "seepage (%)": seep, "discharge (m3/s)": q.to_numpy()},
    index=weeks,
)
print(water.iloc[::4].round(3).to_string())

# %% The nitrate of the seepage, week by week

# The seepage cells carry the nitrate of the top layer to the streams. The aquifer starts at
# 100 mg/L and the recharge brings 50 mg/L, so the nitrate falls while it rains, then slowly
# through the dry months as the old water decays. The run stores kg/m3, 1 kg/m3 is 1000 mg/L.
conc = run.field("seepage_concentration").values[:, inside] * 1000.0  # mg/L, NaN where no seepage
stats = pd.DataFrame(
    {
        "min": np.nanmin(conc, axis=1),
        "mean": np.nanmean(conc, axis=1),
        "max": np.nanmax(conc, axis=1),
    },
    index=weeks,
)
print(stats.iloc[::4].round(1).to_string())

# The mean with its spread, and the recharge behind. A figure of the script, the run draws the
# maps of January and October.
fig, ax = plt.subplots(figsize=(9, 4))
ax.plot(weeks, stats["mean"], color="forestgreen", lw=2, label="mean of the seepage cells")
ax.fill_between(weeks, stats["min"], stats["max"], color="forestgreen", alpha=0.2)
ax.axhline(50.0, color="darkorange", lw=1, label="nitrate of the recharge")
ax.set(ylabel="NO3 (mg/L)", ylim=(30, 100), title="Nitrate of the seepage cells, drought year 2003")
ax.legend(loc="upper right")
rain_ax = ax.twinx()
rain_ax.step(weeks, rain, where="post", color="dodgerblue", lw=1.5)
rain_ax.set_ylabel("recharge (mm/day)", color="dodgerblue")
fig.savefig(FIGURES / "seepage_nitrate_by_week.png", dpi=150, bbox_inches="tight")

# %% The travel times of the particles

tracks = hmp.figures.residence_times_table(run)
left = tracks[~tracks["still_in_aquifer"] & tracks["travel_time"].notna()]
years = np.sort(left["travel_time"].to_numpy()) / (365.25 * 86400.0)
med, p10, p90 = np.median(years), np.quantile(years, 0.1), np.quantile(years, 0.9)
print(f"{len(years)} particles, median {med:.1f} yr, p10 {p10:.1f} yr, p90 {p90:.0f} yr")

# %% One more figure, asked from the sealed run

# The run already drew the maps of the nitrate in January and October; here June, drawn again
# from the sealed run, so nothing is solved again.
hmp.figures.map(
    run,
    "seepage_concentration",
    time="2003-06-15",
    overlays=["outline", "streams"],
    limits=[30.0, 100.0],
).savefig(FIGURES / "seepage_nitrate_june.png", dpi=150)
print(FIGURES)
