# Changes from HydroModPy 2

A project file written for HydroModPy 2 is refused at load, and the message names the section each
old one moved to. There is no converter for the whole file, so it is rewritten in the sections
below. `hmp init` writes an example to start from. `hmp explain <key>` and the
{doc}`parameters <parameters/index>` give every key of today.

## Sections

| HydroModPy 2 | Now |
|---|---|
| `[simulation]`, `[simulation.time]` | {toml}`run` for the name, window and step, {toml}`study` for who did it |
| `[spinup]` | {toml}`run.spinup` |
| `[observation]` points | {toml}`run.points` |
| `[geographic]` | {toml}`site` |
| `[domain]` | {toml}`model.thickness`, {toml}`model.bottom`, {toml}`model.layers`, {toml}`model.zones` |
| `[flow.param.K]` | {toml}`model.K`, the same for the other properties |
| `[flow.ic]` | {toml}`model.initial` |
| `[flow.bc]` | {toml}`model.boundaries` for heads, {toml}`model.drain` for drainage |
| `[flow.sinks_sources]` | {toml}`model.recharge`, {toml}`model.wells`, {toml}`model.streams`, {toml}`model.lakes` |
| `[solver]` | {toml}`solver`, with {toml}`model.top`, {toml}`model.drain` and {toml}`model.evapotranspiration` for what belongs to the aquifer |
| `[transport.<solver>]` | `[transport.<name>]` with a `solver` key |
| `[recharge_estimates]` | {toml}`model.recharge_estimates` |
| `[publication]` | {toml}`study` |
| `[display]` | {toml}`figures.draw`, one table per figure |
| `[overview]` | {toml}`run.mode` = `"prepare"` and {toml}`figures.report` = `true` |
| `[workflow] mode` | {toml}`run.mode` |
| `[workspace]`, `edition`, `simulation.process` | removed, there is nothing to write |

## Data

The keys inside a section mostly keep their name. These sections are renamed.

| HydroModPy 2 | Now |
|---|---|
| `data.etp` | {toml}`data.pet` |
| `data.hydrometry` | {toml}`data.discharge` |
| `data.piezometry` | {toml}`data.groundwater_level` |
| `data.intermittency` | {toml}`data.flow_state` |
| `data.oceanic` | {toml}`data.sea_level` |
| `data.lake_levels` | {toml}`data.lake_level` |
| `data.substratum`, `data.layer_base`, `data.property_map` | {toml}`data.maps` |
| `data.volume_closure` | {toml}`data.closure` |

## Calibration

The turnkey protocols are gone. A calibration lists what it fits, the targets it scores and, when
it runs in steps, its phases ({doc}`/guides/calibrate/write-calibration-phases`).

| HydroModPy 2 | Now |
|---|---|
| `calibration.outputs`, `calibration.objective_blocks` | {toml}`calibration.targets`, one table per target with its metric |
| `calibration.parameters.<name>.path` | {toml}`calibration.parameters.<name>.key` |
| `hmp config targets <file>` | `hmp explain calibration.parameters --project <file>` |
| the parameter `ru` | `capacity`, for {toml}`model.soil.capacity` |
| `calibration.window` | {toml}`calibration.period` |
| `calibration.validation_window` | {toml}`calibration.check_period` |
| `calibration.protocol` | {toml}`calibration.phases` |
| `calibration.aggregate.min_samples` | {toml}`calibration.targets.<name>.min_samples`, for each station of the target |
| `calibration.method_options` | the options go in the table of {toml}`calibration.method` |

## Many catchments

`sites.recipes` is {toml}`sites.cases`. The run and summary options of `[sites]` are gone, apart
from {toml}`sites.parallel`.

## In Python

`hmp.Project` and `hmp.Lab` are gone. A script calls functions on a project read by
`hmp.config.load`, as {doc}`python` shows.

## Numbers

Most results match HydroModPy 2. These differ, because the computation was wrong or was changed.

| Result | What changed |
|---|---|
| Transport over several periods | `sconc_input` applies to every period, the first one was dropped |
| MT3DMS | It reads the porosity and the advection scheme of the TOML |
| GWT with evaporation | The evaporated water leaves its solute in the cell |
| Solute mass leaving by seepage | Taken from the layer the water comes from, and summed in kg |
| MODPATH start points | A forward particle starts at the water table |
| `travel_time` | The time of the particle released in each cell, no longer a mean of the paths below it |
| Travel times of MODFLOW 6 PRT | A particle leaves by the ground with the water of the drain. It passed under it before, so the times were too long: on example 11 the mean goes from 6.3 to 1.2 years, and the volume over the flow is 1.3 years |
| Mean residence time | Weighted by recharge, the particles still in the aquifer are counted apart |
| Lake budget | The exchange through the bed is counted once, and the outflow has its sign |
| `aquifer_to_lake` | Read from the budget. It was wrong when a bank stood above the lake stage |
| MODFLOW 6 | Version 6.8.2 in place of 6.6.3. It corrects XT3D with Newton, so the heads on triangles move by up to 6 mm |
| MODFLOW 6 with several layers | The vertical flow follows the real thickness of the top layer. Heads move by up to 2 cm on the test case of a dam, where this thickness varies |
| Boussinesq | The flux of a cell held at a moving head leaves out its storage, so the budget closes |
| Lakes and streams | The runoff excludes the area of the lakes |
| Cells a stream crosses | They keep the drain of the ground, sent to the reach. The bed was their only exit, so the water table could stand metres above the valley floor. {toml}`model.streams.<name>.bank_drain` `= false` gives version 2 back |
| Bed of a stream traced on the DEM | At least 0.5 m under the ground of its cell. It was at the altitude of the DEM, so the stream stood above the drain beside it. {toml}`model.streams.<name>.bed_incision` `= 0` gives version 2 back |
| Discharge of a catchment with streams | Read at the last reach of the catchment, and the runoff goes to its reaches only. It was read at the edge of the model, with the water of the margin of {toml}`site.buffer` |
| Steady periods | Every one is solved, not only the first |
| Daily accumulations of ERA5 | The first hour of a day is kept, so no rain is lost |
| Threshold of the simulated network | It reads the mean recharge the solver receives |
| Vector maps on the grid | Every cell a line crosses is marked, so a reference network has more cells |
| Mean K and Sy of a recession | Taken over the saturated volume, a thin layer counts for its thickness |
| Estimates on monthly records | A monthly value stands for every day of its month |
| Island on a synthetic site | `center_y` counts from the south, an island off the centre moves |
| Calibration | Each value comes with an interval, computed differently from before |

Compare a run with your former one before you rely on it.
