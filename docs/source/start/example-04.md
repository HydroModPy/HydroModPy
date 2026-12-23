---
run: example-04
# With Sy = 0.001 MODFLOW converges on the cells of the example, in three minutes, and not on
# the large cells of the test.
run-replace: ["model4.Sy, 0.001", "model4.Sy, 0.01"]
---

# Example 04: the Nançon through the seasons

Example 04 models the Nançon catchment at Lécousse (Ille-et-Vilaine, 65 km2) with MODFLOW 6,
month by month from 2000 to 2002. The catchment is cut out of a regional 75 m DEM upstream
of its outlet, in a box of 172 by 157 cells widened by 10 % of the square root of its area.
The aquifer is one 30 m layer, drained at the ground surface. As the recharge swings between
wet winters and dry summers, the cells where the water table reaches the ground (the seepage
cells) spread out and draw back.

The example is a folder of `examples/projects/` with three things: a `project.toml` that `hmp
run` plays in about two minutes, a `README.md` that says what comes out, and a
`py1_run_and_plot.py` that plays the same file step by step from Python.

## Get the example

The example reads data files that sit beside the examples, in `examples/data/`, so run it in a
checkout of the repository:

```bash
git clone https://github.com/HydroModPy/HydroModPy.git
cd HydroModPy/examples/projects/04_streamflow_intermittence_in_transient
hmp run project.toml
```

`hmp example` lists the examples with their titles, and `hmp example <name>` says what one
holds.

## The project file

`[run]` names the run and cuts the time: {toml}`run.name` = `nancon_intermittence_mf6`,
{toml}`run.start` and {toml}`run.end` from 2000 to 2002, {toml}`run.step` = `"1 month"`, and
{toml}`run.first_period` = `"steady"`, so January 2000 is solved in steady state under the
recharge of that month and the run starts from a wet winter water table.

`[site]` names the catchment: {toml}`site.name` = `nancon`, its gauge {toml}`site.gauge`, the
CRS, the outlet {toml}`site.outlet` snapped in its {toml}`site.snap_window`, and the DEM
conditioned by {toml}`site.conditioning` = `"breach"`.

`[data]` lists what the run reads, each from a file of the data folder beside the examples,
with `source = "file"` and a `path`: the DEM, the mapped stream network, the gauged
discharge, and the monthly recharge and runoff of the catchment. The mapped streams and the
gauge are what the model is compared with; the model does not read them as inputs of the flow.

`[model]` gives the aquifer: {toml}`model.thickness` = `"30 m"`, {toml}`model.K`,
{toml}`model.Sy`, {toml}`model.Ss`, and {toml}`model.drain` = true for the seepage at the
ground. {toml}`model.recharge.steady_rate` = `"first"` takes the recharge of the first month
for the steady period.

`[figures]` draws at the end of the run, in `runs/nancon_intermittence_mf6/figures/`: the id
card of the catchment, the ground with the mesh, the water-table depth with the seepage cells
of October 2002, a south-north section through the outlet, the share of the 36 months each
cell seeps, the discharge against the gauge on a log axis, the network expansion, and the
water budget. {toml}`figures.on_error` = `"raise"` stops the run on a figure that fails, so a
broken one cannot go unseen. `hmp figure <run>` lists the figures a run can draw, and
`hmp figure <run> <name>` draws one again from Python options. {toml}`figures.report` = `true`
also writes `report.html`, one page with these figures, the main ones of a run, and the reason
of each figure that is missing.

`[[export]]` blocks write files in `runs/nancon_intermittence_mf6/exports/`: the catchment
and the mapped streams as GeoPackage, the water-table depth and the seepage mask of October
2002 as GeoTIFF, the simulated and gauged discharge and the monthly water budget as CSV.

## Run it and read it

```bash
hmp check project.toml
hmp run project.toml
hmp show nancon_intermittence_mf6
hmp show nancon_intermittence_mf6 water_table_depth -o json
hmp status
```

Over the 36 months the water table ranges from 95.71 to 208.73 m and the discharge from 0.367
to 2.538 m3/s. The water balance closes to 2.3e-05 % at the worst month. The NSE of the
discharge against the gauge is 0.88 over the whole run, and 0.966 on 2001-2002 once the
spin-up year 2000 is left out. The catchment seeps the least in September and October 2002
(1.6 % of its cells) and the most in January 2001 (7.0 %): the network breathes with the recharge.

Run the unchanged file again and nothing is computed. Change one key with
`hmp run project.toml --set model.K=1e-5` and the run is written as
`nancon_intermittence_mf6_v2`. Name the folders to compare the two, because a name without
`runs/` means its last version:

```bash
hmp compare runs/nancon_intermittence_mf6 runs/nancon_intermittence_mf6_v2
hmp compare runs/nancon_intermittence_mf6 runs/nancon_intermittence_mf6_v2 --field head
```

The first says which options, scores and budget terms differ, the second gives the statistics
of the difference of the heads.

## The script

`py1_run_and_plot.py` sits next to the file and runs from any folder:

```bash
python py1_run_and_plot.py
```

It plays the project one step at a time with `hmp.prepare`: the site, the records of the
gauge, the mesh, then the `Model` with its recharge on the cells. Look at each one before the
solve, change it, then run:

```python
import dataclasses
import numpy as np
import hydromodpy as hmp

project = hmp.config.load("project.toml")
prepared = hmp.prepare(project)               # site, data, mesh and Model
model, grid = prepared.model, prepared.grid
print(grid.shape, model.thickness, model.K)

run = hmp.run(project)                       # the run of project.toml
print(float(run.field("water_table_altitude").max()))
print(run.score(period=("2001-01-01", "2002-12-31")))

# one hypothesis by hand: a smaller Sy, four solver steps a month
project4 = hmp.config.load("project.toml", set={"run.substeps": 4})
model4 = hmp.prepare(project4).model
dry = hmp.run(project4, model=dataclasses.replace(model4, Sy=np.full_like(model4.Sy, 0.001)))
```

The `Sy` of the `Model` holds one value per layer and cell, so the script writes a full array.
`dataclasses.replace(model, Sy=...)` is the way to state a hypothesis: the `Model` is a
frozen dataclass, and `hmp.run(project, model=...)` records what the script changed in the
run (`edits.zarr`), so the run replays. With Sy = 0.001 the water table moves by metres in a
month, so the script also sets {toml}`run.substeps` = 4; the network then swings wider, from
0.2 % of the cells in September 2001 to 9.5 % in November 2000, and the NSE on 2001-2002 falls
to 0.648: the storage is what damps the winter peaks.

The script draws four figures from Python with `hmp.figures.hydrograph`,
`hmp.figures.network`, `hmp.figures.map` and `hmp.figures.section`, and reads the runs back
with `run.field`, `run.series`, `run.table` and `run.score`. {doc}`../guides/build/run-step-by-step`
shows the same steps one by one.

## Then

{doc}`../guides/calibrate/calibrate-k` fits K of a catchment on its mapped streams, and
{doc}`../guides/calibrate/write-calibration-phases` writes the phases of such a search.
