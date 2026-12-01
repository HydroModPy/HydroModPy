"""Read the eight cases back: the scores of each catchment and recipe, the calibrations,
the series and the figures.

Nothing is solved again. The runs are read through the project: the table of the cases, the
set of the runs, the sessions of the calibrations, one run at a time, and the figures of
HydroModPy drawn on demand. The last cell draws a figure of its own from what the runs hold.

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

# One row per run, named by its case, with the parameters and the scores at the gauge on
# the [metrics] window, 2016 to 2020. The run of a calibration is the one of its best trial.
table = runs.to_dataframe(params=["K", "Sy"], metrics=["kge", "nse_log", "pbias"])
table = table.merge(
    project.cases[["case_id", "site", "recipe"]], left_on="name", right_on="case_id"
)
print(table.pivot(index="site", columns="recipe", values="kge").round(2).to_string())

# %% The best case of each catchment

# label=None ranks every completed run, the simulations with the runs the calibrations kept.
best = project.best_runs("kge", label=None)
print(best[["site", "recipe", "kge", "K", "Sy"]].to_string(index=False))

# %% The calibrations

# A calibration case keeps a session, its trials and its phases, and promotes the run of
# its best trial into runs/<case>/.
session = project.sessions["flume-calibration"]
print(session)
print(session.best_parameters, session.best_cost)
trials = session.trials
print(trials.groupby("phase")["cost"].describe()[["count", "min", "max"]].to_string())

# The cost of every trial against its parameter, phase by phase.
print(session.figure("calibration_progress", save=FIGURES / "flume_calibration.png"))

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

run = project["flume-calibration"]
print(run)
print(run.parameters)

# The factor F that multiplied the SIM2 recharge and runoff, computed against the gauge.
print(run.checks.volume_closure)

# The simulated discharge has one value per month, dated by the end of its month. The gauge
# has one value per day.
simulated = run.timeseries("discharge")
observed = run.timeseries("discharge", source="observed")
print(f"{len(simulated)} months simulated, {len(observed)} days gauged")

# The recharge MODFLOW received, in m/s, one value per month, here in mm/year.
recharge = run.recharge_forcing() * 86400 * 1000 * 365.25
print(f"recharge {recharge.mean():.0f} mm/year")

# %% Figures of HydroModPy, drawn on demand

# The discharge of the two recipes of one catchment as a band against the gauge.
print(project.runs(site="flume").figure("ensemble_band", save=FIGURES / "flume_recipes.png"))

# Any figure a [[display.figure]] table can ask for, on any run.
print(run.figure("hydrograph", scale="log", save=FIGURES / "flume_calibration_hydrograph.png"))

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
