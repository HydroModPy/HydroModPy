"""Read the twelve runs back: the scores of each catchment and recipe, the series, the figures.

Nothing is solved again. The runs are read through the project: the table of the cases, the
set of the runs, one run at a time, and the figures of HydroModPy drawn on demand. The last
cell draws a figure of its own from what the runs hold.

    hmp run project.toml
    python py2_explore_the_results.py

The figures of this script land in summary/python/.
"""

# %% Open the project and its runs

from pathlib import Path

import matplotlib.pyplot as plt

import hydromodpy as hmp

HERE = Path(__file__).resolve().parent
FIGURES = HERE / "summary" / "python"
FIGURES.mkdir(parents=True, exist_ok=True)

project = hmp.open(HERE)
runs = project.runs()
print(runs)

# %% Where each case stands

print(project.cases[["case_id", "site", "recipe", "status", "nse"]].to_string(index=False))

# %% The scores of every case, catchment by recipe

# `score` reads the stored series of each run again, here on the [metrics] window of the
# runs, 2016 to 2020. Its `run` column is the case, which the table of the cases splits
# into a catchment and a recipe.
scores = runs.score(metrics=["kge", "nse_log", "pbias"])
scores = scores.merge(
    project.cases[["case_id", "site", "recipe"]], left_on="run", right_on="case_id"
)
kge = scores[scores["metric"] == "kge"].pivot(index="site", columns="recipe", values="value")
print(kge.round(2).to_string())

# %% The best case of each catchment

# These cases are simulations, not calibrations, so label=None ranks them all.
best = project.best_runs("kge", label=None)
best = best.merge(project.cases[["case_id", "recipe"]], on="case_id")
print(best[["site", "recipe", "kge", "K", "Sy"]].to_string(index=False))

# %% The same runs scored on the summers alone

# A window and a set of months are chosen after the fact. July to September of 2016 to
# 2020 asks whether the low flows hold, which the score of the whole year hides.
summers = runs.score(
    windows={"summers": ("2016-01-01", "2020-12-31")}, months=[7, 8, 9], metrics=["pbias"]
)
summers = summers.merge(
    project.cases[["case_id", "site", "recipe"]], left_on="run", right_on="case_id"
)
print(summers.pivot(index="site", columns="recipe", values="value").round(0).to_string())

# %% One run: its parameters, its series, its forcing

run = project["flume-low_sy"]
print(run)
print(run.parameters)

# The simulated discharge has one value per month, dated by the end of its month. The gauge
# has one value per day.
simulated = run.timeseries("discharge")
observed = run.timeseries("discharge", source="observed")
print(f"{len(simulated)} months simulated, {len(observed)} days gauged")

# The recharge the soil reservoir sent to MODFLOW, in m/s, one value per month.
recharge = run.recharge_forcing() * 86400 * 1000 * 365.25
print(f"recharge {recharge.mean():.0f} mm/year, {(recharge == 0).sum()} dry months of 72")

# %% Figures of HydroModPy, drawn on demand

# The discharge of the three recipes of one catchment as a band against the gauge.
print(project.runs(site="flume").figure("ensemble_band", save=FIGURES / "flume_recipes.png"))

# Any figure a [[display.figure]] table can ask for, on any run.
print(run.figure("hydrograph", scale="log", save=FIGURES / "flume_low_sy_hydrograph.png"))

# %% A figure of our own: the four catchments and their best case

fig = plt.figure(figsize=(12, 7), layout="constrained")
grid = fig.add_gridspec(2, 3, width_ratios=[1.3, 1, 1])
ax_map = fig.add_subplot(grid[:, 0])
panels = [fig.add_subplot(grid[i // 2, 1 + i % 2]) for i in range(4)]
norm = plt.Normalize(best["kge"].min(), best["kge"].max())

for ax, row in zip(panels, best.itertuples(), strict=True):
    best_run = project[row.case_id]
    label = project.sites.set_index("site").loc[row.site, "label"]

    # The catchment, coloured by the KGE of its best case.
    watershed = best_run.read("watershed")
    watershed.plot(ax=ax_map, color=plt.cm.viridis(norm(row.kge)), edgecolor="black")
    centre = watershed.geometry.union_all().representative_point()
    ax_map.annotate(row.site, (centre.x, centre.y), ha="center", fontsize=9)

    # The gauge day by day, and the model month by month.
    gauged = best_run.timeseries("discharge", source="observed")
    model = best_run.timeseries("discharge")
    ax.plot(gauged.index, gauged.to_numpy(), color="0.6", lw=0.6, label="gauge, daily")
    ax.step(
        model.index,
        model.to_numpy(),
        where="pre",
        color="tab:blue",
        lw=1.4,
        label=f"{row.recipe}, monthly",
    )
    ax.set_yscale("log")
    ax.set_title(f"{label}\nKGE {row.kge:.2f}", fontsize=10)
    ax.set_ylabel("discharge (m³/s)")
    ax.legend(fontsize=8, loc="lower left")

ax_map.set_aspect("equal")
ax_map.set_axis_off()
ax_map.set_title("KGE of the best case, 2016-2020")
fig.colorbar(plt.cm.ScalarMappable(norm=norm, cmap="viridis"), ax=ax_map, shrink=0.6, label="KGE")
fig.savefig(FIGURES / "four_catchments.png", dpi=150)
print(FIGURES / "four_catchments.png")
