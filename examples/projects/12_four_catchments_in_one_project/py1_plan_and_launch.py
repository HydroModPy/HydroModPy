"""Plan the eight cases of project.toml, look at the data of one catchment, launch, gather.

This script does from Python what `hmp run project.toml` does from the shell, one step at a
time: it reads the table of catchments, resolves the plan, opens one case in the lab to see
its data before anything is solved, launches the cases, and writes summary/.

Run it cell by cell (# %%) in an editor, or whole:

    python py1_plan_and_launch.py

The first run downloads the DEM, the streams, the discharge, the recharge and the runoff of
the four catchments, and the next ones read them from the cache.
"""

# %% Open the project

from pathlib import Path

import hydromodpy as hmp

HERE = Path(__file__).resolve().parent

# A folder that holds a project.toml opens as a Project.
project = hmp.open(HERE)
print(project)

# %% The catchments

# One row per row of catchments.csv, the outlet as a point in the CRS of the project.
print(project.sites[["site", "label", "gauge", "geometry"]].to_string(index=False))

# %% The plan

# The plan crosses the four catchments with the two recipes. Each case is one resolved
# document: model.toml, then project.toml, then the recipe, then the row of its catchment.
plan = project.plan()
for case in plan.cases:
    gauge = case.document["site"]["gauge"]
    phases = [phase["name"] for phase in case.document.get("calibration", {}).get("phases", [])]
    figures = len(case.document["display"]["figure"])
    print(f"{case.case_id:20s} {case.kind:11s} gauge {gauge} phases {phases} {figures} figures")

# %% The data of one catchment, before any solve

# The lab plays the steps of one case in memory and writes no run. Up to load_data it draws
# the catchment, downloads or reads its data, and multiplies the SIM2 recharge and runoff by
# the factor F of [data.volume_closure], which it prints.
flume = next(case for case in plan.cases if case.case_id == "flume-simulation")
lab = hmp.Lab(flume.document, base=project.root)
state = lab.advance("load_data")
print(state.data)

# Each family holds what its source returned: SIM2 a daily grid averaged over the catchment,
# Hub'Eau one table per station.
recharge = state.data.recharge.fields[0].data["recharge"]
print(f"SIM2 recharge: {dict(recharge.sizes)}, {float(recharge.mean()) * 365.25:.0f} mm/year")
gauge = state.data.hydrometry.points[0]
print(gauge.data.set_index("datetime")["value"].describe().round(3).to_string())
lab.close()

# %% Launch

# One process per case, eight solves side by side as [sites.run] says, a calibration
# counting its four trials. A case already done with the same configuration is not solved
# again. Once the cases are done, the launch writes summary/.
report = project.launch()
print(report)

# %% Where each case stands

# The plan joined to what each case left on disk: its status and the NSE at its gauge.
print(project.status())
print(project.cases[["case_id", "status", "nse"]].to_string(index=False))

# %% summary/ again

# The launch wrote summary/. Collect writes it again from what is on disk, after a case
# run alone or a change of [sites.summary]: one table per case and per catchment, the two
# figures of [sites.summary], a report and a README.
paths = project.collect()
print(paths.by_site, paths.figures)
