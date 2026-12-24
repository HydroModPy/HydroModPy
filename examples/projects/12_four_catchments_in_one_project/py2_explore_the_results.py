"""Read the four cases back: their table, their scores, one run inside, the figures.

    hmp run project.toml --data-root "$CACHE"
    python py2_explore_the_results.py

Nothing is solved again. The table the campaign wrote in campaigns/ is read, then one
run at a time for its fields, its tables and its series, and the figures of HydroModPy
are drawn on demand into summary/. When run_calibration.toml has run, its session gives the
values it found per catchment, as columns to copy into catchments.csv.
"""

# %% Setup

from pathlib import Path

import pandas as pd

import hydromodpy as hmp
from hydromodpy.call import Call
from hydromodpy.platform import cache_dir

HERE = Path(__file__).resolve().parent
PROJECT = HERE / "project.toml"
FIGURES = HERE / "summary"
FIGURES.mkdir(exist_ok=True)
# The data cache the runs read is the shared cache of the library.
CALL = Call.local(HERE, data_root=cache_dir())


def main() -> None:
    project = hmp.config.load(PROJECT)

    # %% The table of the campaign

    # One row per case: the columns of catchments.csv, the run, its status, its scores
    # and the parameters its run holds.
    results = hmp.sites.read_results(HERE / "campaigns" / f"{project.run.name}.parquet")
    print(results.drop(columns="geometry").to_string(index=False))

    # %% The scores of each catchment, computed now on 2016-2020

    # A plain run keeps no score table: run.score computes one from the record it kept.
    window = ("2016-01-01", "2020-12-31")
    rows = []
    for run in hmp.runs.find(HERE):
        if run.status != "completed":
            continue
        checks = run.table("checks").set_index("name")["value"]
        rows.append(
            {
                "run": run.name,
                "nse_log": run.score("discharge", "nse_log", period=window),
                "pbias_%": run.score("discharge", "pbias", period=window),
                "budget_error_%": checks["water_budget_percent_discrepancy"],
            }
        )
    print(pd.DataFrame(rows).to_string(index=False))

    # %% One run inside: its fields, its tables, its series

    run = hmp.runs.open(HERE / "runs" / "flume")
    print(run.fields().to_string(index=False))
    head = run.field("head")
    print(
        f"head of the last step: {float(head.isel(time=-1).min()):.1f} to {float(head.isel(time=-1).max()):.1f} m"
    )
    print(run.series("discharge").describe().round(4).to_string())

    # %% The figures of the library, drawn on demand

    # The gauge against the model, and the simulated streams against the mapped ones.
    for name, fig in [
        ("flume_hydrograph", hmp.figures.hydrograph(run, scale="log")),
        ("flume_network", hmp.figures.network(run)),
        ("sites_k", hmp.figures.sites_map(results, "model.K")),
        ("discharge_band", hmp.figures.ensemble_band(results, "discharge", runs=HERE / "runs")),
    ]:
        fig.savefig(FIGURES / f"{name}.png", dpi=150)
        print(FIGURES / f"{name}.png")

    # %% The calibration session, when run_calibration.toml has run

    sessions = sorted((HERE / "sessions").glob("*")) if (HERE / "sessions").is_dir() else []
    if not sessions:
        return
    session = hmp.calibration.open_session(sessions[0])
    print(f"{session.name}: {session.status}")
    print(session.table().to_string(index=False))
    trials = session.trials()
    print(trials.groupby("phase")["cost"].describe()[["count", "min", "max"]].to_string())

    # Its values as columns of the sites table, ready to be copied into catchments.csv,
    # so the next campaign runs each catchment with the K and Sy fitted on it.
    sites = hmp.sites.read(project.root / project.sites.table, project_crs=project.site.crs)
    print(
        hmp.sites.with_calibrated(sites, session.table())
        .drop(columns="geometry")
        .to_string(index=False)
    )


# The figures are drawn in this process only.
if __name__ == "__main__":
    main()
