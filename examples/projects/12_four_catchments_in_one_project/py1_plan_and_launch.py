"""Plan the four catchments of project.toml, look inside one of them, launch, gather.

    python py1_plan_and_launch.py

It does from Python what `hmp campaign project.toml --data-root "$CACHE"` does
from the shell, one step at a time: it reads the table of catchments, prepares one of
them to look at its site, its data and its Model before anything is solved, changes the
Model by hand once and sees what it does to the discharge, then launches the four cases
and reads the table of results they wrote in campaigns/.
"""

# %% Setup

import dataclasses
from pathlib import Path

import hydromodpy as hmp
from hydromodpy.call import Call
from hydromodpy.platform import cache_dir

HERE = Path(__file__).resolve().parent
PROJECT = HERE / "project.toml"
# The downloads go to the shared cache of the library, not to a data/ of this folder.
CALL = Call.local(HERE, data_root=cache_dir())


def main() -> None:
    project = hmp.config.load(PROJECT)

    # %% The table of the catchments

    # One row per catchment; its x_outlet / y_outlet columns became its point geometry.
    sites = hmp.sites.read(project.root / project.sites.table, project_crs=project.site.crs)
    print(sites.drop(columns="geometry").to_string(index=False))

    # %% One catchment prepared by hand, before any solve

    # The project of one row of the table: the same values the campaign lays over it,
    # with the run named after the site as the campaign does.
    row = sites[sites["site"] == "nancon"].iloc[0]
    values = hmp.sites.values_of(row.to_dict(), bind=project.sites.bind) | {"run.name": "nancon"}
    one = hmp.config.load(PROJECT, set=values)
    prepared = hmp.prepare(one, CALL)

    site, step, model = prepared.site, prepared.step, prepared.model
    watershed = site.polygons["watershed"]
    print(
        f"{one.site.name} at {site.outlet}: {site.shape[1]} x {site.shape[0]} cells of {site.dx:g} m, "
        f"catchment {watershed.area / 1e6:.0f} km2"
    )
    print(f"kinds loaded: {', '.join(step.kinds)}")
    gauge = step.loaded["discharge"].records[0]
    print(
        f"gauge {gauge.station_id}: {gauge.values.size} days in {gauge.unit}, mean {gauge.values.mean():.4g}"
    )
    print(step.closure.warning())
    print(
        f"model: K {model.K[0, 0]:.2g} m/s, Sy {model.Sy[0, 0]:.2g}, "
        f"recharge {model.recharge.shape[0]} periods on {model.grid.n_cells} cells"
    )

    # %% One change by hand: ten times the conductivity, everything else the same

    # The Model is frozen, dataclasses.replace gives another one, and the run keeps the edit.
    # The drain conductance was built from the K of the file and stays: only the aquifer changes.
    base = hmp.run(one, CALL)
    tenfold = hmp.config.load(PROJECT, set={**values, "run.name": "nancon_k10"})
    fast = hmp.run(tenfold, CALL, model=dataclasses.replace(model, K=10.0 * model.K))
    checks = base.table("checks").set_index("name")["value"]
    print(
        f"K x 10: mean discharge {base.series('discharge').mean():.4g} -> "
        f"{fast.series('discharge').mean():.4g} m3/s, "
        f"water budget error of the first {checks['water_budget_percent_discrepancy']:.2g} %"
    )

    # %% Launch the four cases

    # One process per catchment, four at once as [sites] parallel says. A case whose
    # solution is already under runs/ is not solved again. The table lands in campaigns/.
    frame = hmp.campaign.run_project(project, CALL)
    columns = ["site", "run", "status", "seconds", "catchment_area", "model.K", "model.Sy"]
    print(frame[[c for c in columns if c in frame.columns]].to_string(index=False))


# The cases play in other processes, which import this file again.
if __name__ == "__main__":
    main()
