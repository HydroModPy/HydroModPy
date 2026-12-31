# Changelog

All notable changes to HydroModPy are listed here, newest first. The file follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

Each release lists what was added, changed, deprecated, removed, fixed or secured. Under
`Numbers` it also lists every change that moves a stored or printed number, with its size.

During development, write each change under `[Unreleased]`, in a line or two that a user can act
on. At a release, rename that section to `## [vX.Y.Z] - YYYY-MM-DD` and open a new empty
`[Unreleased]`. The long development notes of 2.0.0 are kept in
`docs/changes-during-the-alphas.md`.

<!-- releases start here -->

---

## [Unreleased]

### Added

- `[[model.lakes.<name>.outlets]] type = "gate"` is a gate the operator moves. Its discharge follows the stage computed at each step, by a `law`, a `curve` or an `opening`, and with a `target` it brings the lake back to that stage in the time `response`, above a `minimum`. The run stores `gate_outflow`.
- `drowned = true` on a weir with `to` lets the lake below cover the crest, so a forebay and its reservoir move as one above the sill. Both need the `api` runner of `modflow6`.
- `[mesh.rivers] by_order = { 1 = "10 m", 2 = "20 m" }` sizes the cells along the rivers by the Strahler order of the network traced from the DEM.
- `[model.streams.<name>] bank_drain`, on by default, keeps the drain of the ground in the cells a stream crosses and sends its water to the reach, with the same packages as the MODFLOW 6 example `ex-gwf-drn-p01` (DRN, MVR, SFR). `hmp check`, `hmp run` and the log of a run say which exits these cells have. `false` leaves the bed as their only exit, as in version 2.
- `[model.streams.<name>] bed_incision` takes one depth or one per Strahler order, `{ by_order = { 1 = 0.3, 2 = 0.5, 3 = 1.0 } }`, and a calibration can look for it. It is 0.5 m by default, so that the water of the channel does not come back through the drain beside it. `0` keeps the altitude of the DEM, as in version 2. `max_bed_sag` is counted from the altitude the DEM gives when it is lower, so a bed the DEM puts deep in its cell does not rise. A network written in `reaches` keeps its `top`, and refuses the key.
- `hmp check` and `hmp run` warn when the bed of a stream lets out more than 5 times less water than the drain it replaces (`widest_drain_ratio`).
- `hmp check` and `hmp run` say again what version 2 warned about, where the solver converges on a model you may not have meant: a basin of the mesh that is not the catchment, cells cut off or far too thick, a well on a fixed head or that gets dry, an assumed `Sy` or `Ss`, a bed that climbs, a lake whose abacus and mesh do not meet, a wall that stops short. The page "Follow a run" has the list, and each limit is a key.
- A calibration says when a discharge is compared without runoff or without a catchment, when two stations are in one cell, when a station is loaded twice, and when mapped streams are left out.
- When MODFLOW 6 does not converge on triangles with XT3D and Newton, the refusal says to use the `voronoi` engine.
- `[model.boundaries.<place>] conductance` makes the head the one of a far water body: each cell exchanges `conductance * (head - head of the cell)` with it, the GHB package of MODFLOW 6, stored as `budget_general_head`. MODFLOW-NWT and Boussinesq refuse it when the project is read.
- A calibration parameter needs no `key` when it is named like a quantity of the project, anywhere in it: `[calibration.parameters.capacity]` fits `model.soil.capacity`. A name the project has twice, such as the `bed_leakance` of two lakes, is refused with the keys to write. `hmp explain calibration.parameters --project <file>` lists the quantities of a project with their value, `hmp check` says the key of each parameter, and `hmp explain RU` finds a key by its other names.
- `hmp check` says the method each phase uses when none is written, `bisection` or `scipy_nelder_mead`. It showed `None`.
- `hmp check` says what each target of a calibration compares, with the source of its record, and where the recharge comes from: `computed by model.soil from data.precipitation (sim2) and data.pet (sim2)`. The page "Calibrate the soil capacity" fits the capacity on the mean discharge, then K and Sy.
- `locations` of a file source gives the place of one or several stations in the project, so a series needs no location file. A station `F4` reads `F4.csv`, or the name in its `file`, which is also a column a location file may have.
- A series is read from a Parquet file, and one table may hold several stations with `station_column`.
- A CSV with semicolons or tabs, a decimal comma, dates such as `13/02/2016` or accents saved on Windows is read as it is. `date_format`, `decimal` and `nodata` say the rest.
- A run warns when its catchment reaches the edge of the DEM, or when a stream leaves the DEM behind a divide lower than `site.dem_limits.edge_sill`, because its area may be too small. A station whose coordinates cannot be in its CRS is refused (E201).
- `[figures] report = true` writes `report.html` at the end of a run, a calibration or a campaign: one page with the main figures, the ones of `[figures.draw]`, and the reason of each figure that is missing.
- `hmp init --start dem|france|synthetic` writes the first project file of a catchment: from a DEM of yours, from the data served in France, or on a synthetic ground. The page "Model my catchment" goes through the three.
- The documentation checks each TOML block when it is built. Its folders are now `start`, `guides`, `results`, `theory`, `reference`, `contribute` and `about`, and every old address leads to its new page.
- The `pathlines` layer of `[[export]]` writes the path of each particle of a run as a line. `hmp.config.from_dict` makes a project from Python tables, without a TOML file.
- `[solver] lak_implicit = true` puts the lake stage in the same matrix as the heads (the `IMPLICIT` option of the LAK package, new in MODFLOW 6.8). It needs BiCGSTAB and a lake with at least one connection, and is refused otherwise. It cut the outer iterations of a small island lake from 56 to 17 with the same stages, and was slower on a real valley, so it is off by default.
- The provenance of a run made in a container names the image, from `HMP_IMAGE_TAG` and `HMP_IMAGE_DIGEST`.
- `[geographic.catchment] kind = "bbox"` takes a rectangle cut from the DEM, given by `xmin`, `ymin`, `xmax` and `ymax` in the CRS of the project. The edges move out to the nearest pixel edge and no catchment is delineated. `kind = "dem"` keeps the whole DEM, so a rectangle of 8 by 7 km on a DEM of 60 by 60 km went from 1 673 km² in 184 s to 56 km² in 6 s.
- A DEM a provider serves (`bdalti`, `rgealti`, a WCS) now works with a polygon (`kind = "from_polyg_shp"`) and with a rectangle (`kind = "bbox"`). It is asked over the polygon grown by its buffer, or over the rectangle, plus 500 m. Both were refused before, because only an outlet gave the box to download. The 60 km square around an outlet does not change.
- `[run] mode` says what `hmp run` does with the file: `simulation`, `calibration`, `prepare` or `spinup`. A file can hold a model and its `[calibration]`, and the mode says which one is played. Such a file writes its mode, and is refused without it. A table `[sites]` goes with the first three.
- `mode = "prepare"` solves nothing and keeps what the steps up to `[run] until` made, `site`, `data`, `mesh` or `model`, in an ordinary run folder. `site` cuts the catchment out of the DEM with no `[model]` and no solver, in one second for 65 km², and `[[export]]` writes its outline, its streams and its DEM. With `[sites]` it cuts every outlet of the table.
- `hmp init --start catchment` writes the shortest file that cuts a catchment and writes its outline, its streams and its DEM, with no model and no solve.
- With `[figures] report = true`, a run in the mode `prepare` writes the page of its site: the maps, the card, the climate, the records and the list of the stations, each figure also as a file.
- `[site] bbox` and its `crs` are enough to load data without a DEM, with `mode = "prepare"` and `until = "data"`.
- `[run] refused_data` says what a source that does not answer does when a run stops at `data`. `warn`, the default, keeps the others, and the answer names the missing ones under `missing`. `raise` stops the run.
- `[calibration] last_phase` ends a calibration after a phase, and `[sites.slurm]` says what one task of a job array asks of the cluster.
- `[[export]] variable = "inputs"`, or `hmp export <run> inputs`, copies the files a run read, such as the DEM and the forcing grids, to `exports/inputs/`. A file moved or rewritten since the run is refused. Each copy keeps the cache sidecar beside it, as `<file>.json`, which gives the unit, the station code and position and the CRS of the box that the file itself may not carry.
- `--allow-root DIR` on every command that reads or computes confines a call to its folders, repeatable. The project, the configuration and every file the document names must sit under one, or the call is refused before any step. A launched case receives the same roots. A portal that plays a request a user wrote passes the project folder.

- `hmp.run` takes `overlays`, the TOML files merged over a TOML source in order, as `hmp run --overlay` does. Its dry run plans the merged document. Only `hmp.check` took them before.
- `[data] folder` names the folder of the downloads and of the `data:` paths, so several projects share one. `--data-root` wins over it for one command.
- `hmp lock --check` compares the lockfile with the files on disk, writes nothing and fails when they differ.
- `hmp publish project.toml study.zip` archives a whole project: its runs, its calibrations with every trial, its parameters and its data. Unfolded elsewhere, it is a project that reads and plays again. `archive.json` has one flat row per run, `dictionary.json` the unit and the meaning of each name, and a folder of archives is a base that `hmp status`, `hmp query` and DuckDB read (page "Build a shared base").
- `[study] input_licenses` gives a licence to files of yours, so an archive takes them, and `[study] attached` adds scripts and notes. `--all-inputs` takes every input for a private copy and `--no-fields` makes a light one. An archive says whether it is `open` and `whole`, and why not.
- The provenance of a run keeps under `options` the value of every option that moves a number, the defaults too.
- `hmp verify <archive>` checks a folder, a zip or a tar: digests, seals, added files, links, and what it says of its runs and licences.
- `hmp check --inputs` also reads the data and builds the model, and solves nothing.
- `hmp replay --strict` fails when a field differs from the first run.
- `terrain.network_overlap` compares two line networks within a tolerance: matched, missing and extra lengths, F1 and Hausdorff distance, the numbers of `Run.hydrographic_network_comparison_metrics` in HydroModPy 2.
- `[model.boundaries.ocean] level = "record"` makes the sea follow the loaded sea level, period by period.
- Every number that sets how a result is computed is now a key of the project file, with a level: `user`, `expert` or `dev`. Nearly six hundred keys are new, for numbers written in the code before. They are in sub-tables next to what they act on, such as `[mesh.lines]`, `[mesh.quality]`, `[model.soil.budget]`, `[model.weather_limits]`, `[calibration.stopping]`, `[calibration.widths]`, `[data.network]`, `[solver.time_steps]`, `[solver.matrix_solver]` or `[solver.newton_solve]`. A project that writes none of them gives the same numbers. The units, the constants of physics and the coefficients of published laws stay in the code, and the documentation lists them with their reason. The places of labels inside a figure stay in its code too.
- The options of MODFLOW 6, MODFLOW-NWT, MT3D-USGS, MODPATH and PRT that act on heads, concentrations or paths are keys too. The description of each ends with its name in the manual.
- `[figures.style]` sets the colours, the sizes, the fonts and the resolution of every figure, and `hmp figure` and `hmp report` follow the one of the run they draw. `[figures.site]` sets the figures of a site.
- `[[sites.windows]]` scores each site on other periods or months, `Run.score(months = [6, 7, 8, 9])` does it for one run. Nothing is solved again.
- `[calibration.targets.<name>.scoring]` holds the numbers a metric reads beside the two series, such as the floor of the logarithm.
- A unit takes negative powers whatever the time unit: `mm.d-1`, `mm day-1` and `mm·d⁻¹` read as `mm/d`. Only the second did.
- `hmp explain <key>` gives the level, an example line and the rules that tie a key to the others.
- Every destination of `deliver_to` is checked before the first step of a run, a calibration or a campaign, and by `hmp check`: the host is allowed, the password is known, the server answers and enters the folder. A folder that is not on the server is refused, where it was made after the solve.
- `hmp export <run> --deliver` sends again the exports that did not arrive or changed since. `published.jsonl` also holds the deliveries that failed.
- `[sites.hubeau]` writes the sites table from the discharge gauges of a rectangle when its file is not there yet, with bounds on the years and on the area. `hydromodpy.sites.from_hubeau` gives the same table in Python.
- `[calibration] starts`, or `starts` in a phase, plays the search again from other starts. The report has a row per start and warns when two of them end as good as each other at other values.
- The report of a calibration gives the values of every trial that cost at most `[calibration.report] good_cost_share` more than the best one, without a new solve.
- `hmp note <run> "..."` and `hydromodpy.runs.note` write a note on a finished run. `hmp status`, `hmp show` and the report give it.
- `hmp status` and `hmp query` read several projects at once, with a column `project`. So do `hydromodpy.runs.find` and `hydromodpy.runs.query`.

### Changed

- A warning that every trial of a calibration meets is told once, even when its numbers move from one trial to the next.
- A `check_period` that shares a day with the period a phase fits is refused (`E101`), because its score would not be a test. Without a `period`, the whole record is fitted.
- A width by Strahler order (`[model.streams.<name>] width = { by_order = ... }`) is refused when `site.streams.order` is false. Every reach silently took the width of order 1.
- Two calibration parameters that write the same key are refused, and so is a key that names a zone, a lake or a well the project does not have (E101).
- Every function and dataclass of the package has a NumPy docstring: what each argument is, its unit, the meaning of None and where its value comes from. The Python API page shows them.
- `[site] terrain_engine` has one built-in value, `"numpy_d8"`, now the default. It does all the steps the Whitebox engine did, `breach` and `capped_breach` included, with the same results. `numba` is a new dependency: it compiles the terrain loops at the first run, about ten seconds, once per installation. The code comes in part from the MIT-licensed WhiteboxTools, see `NOTICE`.
- `hmp run` shows the logo, one line per step with its time, and a bar for the periods, the trials, the catchments and the downloads. `-v` prints every line of the log and `-q` the errors only. `hmp.run(project, show=True)` draws the same from a script. The display goes to the standard error, and a pipe gets plain lines.
- Every run writes `logs/run.log`, and every calibration `sessions/<name>/logs/run.log`: the steps with their dates, the warnings, the error and the last lines of the solver. There is no project log and no `HMP_NO_PROGRESS` any more.
- What a case of a campaign prints goes to `.hmp/campaign/<campaign>/<case>.log`, a `print` in your own case function included. It came out on the terminal, where cases that run together mixed their lines.
- The solver files have one folder per family: `hydromodpy.solvers.modflow6`, `modflow_nwt` and `boussinesq`, each with `flow` and, for MODFLOW, `solute` and `particles`. In `modflow6`, `lakes` writes the lakes (LAK) and `streams` the rivers (SFR), each on its own. The names in a project file do not change and no number moves. A script that imported a solver file changes its line, `from hydromodpy.solvers import mf6` becoming `from hydromodpy.solvers.modflow6 import flow`.
- `[solver] lak_forcing_mode` is now `forcing_mode`, because it sets how the forcings of the rivers are written as well as those of the lakes.
- Python 3.12 is the oldest version supported. Python 3.11 is refused at install.
- `[model.streams.<name>] storage = true` starts the channels with their water. The stages come from the run or the steady solve the model starts from, else from a steady solve of the first period. The channels of HydroModPy 2 started empty, after a steady first period too: on a channel of 10 km carrying 2 m³/s, the outflow then fell to zero for more than an hour. Every run with streams now keeps the last stage of each reach in `final_state.zarr`.
- `[calibration.targets.<name>] min_samples` replaces `[calibration.aggregate] min_samples` and counts the observations of each station that have a value of the model. A trial with fewer fails and the search goes on. The column `n_samples` of the table `metrics` counts the observations really compared, where it counted all of them. The session and `Run.score` warn when some are left out, which happens in the dry cells of a run without Newton.
- MODFLOW 6 goes from 6.6.3 to 6.8.2 (release 30.0 of the USGS executables) and FloPy to 3.12. Each release has its own folder, `bin-30.0` in the cache, so an older set of binaries stays in place. A missing binary is refused with `hmp install-binaries`, the command that fetches it. The library runner stops on a MODFLOW version it was not tested with, and the executable runner warns.
- MODFLOW 6 runs through its library by default, one process per run. `runner = "subprocess"` runs `mf6` and gives the same heads and flows. `xmipy` is now installed with the package, so the `mf6api` extra is gone.
- Every failed solve has a named error with either runner: no convergence, refused input, time limit, killed process. Where MODFLOW prints why it stopped, the message quotes its last lines, and it names the listing otherwise.
- `hmp` reads a project file, an overlay or a base file in JSON when its name ends in `.json`, with the keys of the TOML. `null` is a key that is not written. It takes the place of the `hydromodpy.request.v1` request, whose `config` goes to the top of the file. With `-o json` a refusal is a JSON object too, with `error` and `exit_code`.
- A bisection stopped by `solve_time_limit_s` now says what to change. When one end of the bracket ran past the limit, the error (`HMPY.E602`) says to move that bound of K inward and run again. When every solve ran past it, it says that moving the bounds does not help, and that a smaller catchment, a coarser mesh or a higher limit does. The solver message no longer tells a calibration to raise the limit first.
- With `kind = "from_polyg_shp"` and a DEM file larger than the domain, the DEM is cut to the box of the polygon grown by its buffer and 500 m before the fill and the routing, the same box a provider download uses. On a DEM of the Finistère at 250 m the run fell from 8.6 s to 4 s with the same `watershed_fill`. A depression that spilled more than 500 m outside the buffer now spills at the edge of the box.
- A grid the data cache writes, such as SIM2 precipitation, now carries the CF attribute `units` of its variable (`mm/day`) and a global `crs` attribute, so a NetCDF handed out by `[[export]] variable = "inputs"` reads alone. A grid already in the cache keeps its bytes, and only a grid fetched from now on changes its sha256.
- A `[data.<variable>]` section that loads nothing, no station, grid or table, now says so on screen with its window. A gauge search that found no station used to leave a run without its gauge and without a word.
- In a `Model`, `terminal_lake` of a stream network counts the lakes from 0, as everything else there, and -1 still means none. The column rule `modflow_column` is now `layered_column`, because MODFLOW is not its only reader. `LakeBed.marnage` is now `moving_shore`, `sfr_to_lake_transfers` is `stream_to_lake_transfers`, and `height_above_stream` is in `hydromodpy.terrain.hand`. These matter only to a solver plugin or to a script that reads a `Model`. In the mesh notes of a run, `structure:voile` is now `structure:cutoff_wall`, and the note on gaps gives the number of points measured, which it called gaps.
- `check_period` that no series target reads is refused.
- In the mode `calibration`, `hmp check` refuses what a calibration refuses and shows one row per search.
- A search of K on a stream network is refused when a written `model.drain.floor` holds a conductance.
- A sites table cannot use `run`, `status`, `label`, `error`, `seconds` or `catchment_area`, unless it is a former table of results.
- A number in a date column that is neither YYYYMMDD nor Unix milliseconds is refused.
- `[data.dem]` takes exactly one source.
- `pathlines.paths` and `endpoints`: start is where the water enters the aquifer, exit where it leaves.
- `site.crs` description now states that it must match the DEM CRS when both are set and is only needed for an untagged DEM or a synthetic site.
- `site.synthetic.shape` description now calls the `radial_island` profile a dome rather than a cone.
- `[mesh.rivers]`, `[mesh.lakes]`, `[mesh.wells]` and `[[mesh.zones]]` are now refused with `HMPY.E101` on `regular`, `catchment` and read (`mesh.path`) meshes instead of being silently ignored.
- Per-cell mesh quality measures (`cell_area`, `neighbour_ratio`, `center_offset`, `nonorthogonality`, `bisection_offset`, `min_angle`, `max_angle`, `concavity`) are computed on demand with `hydromodpy.mesh.quality.cell_quality(run.grid())`.
- The mode `spinup` refuses a steady first period and a `[run.spinup]` date that is not a date.
- `[model.evapotranspiration]` that would remove no water is refused.
- A flow solver declares the boundary classes it reads in `BOUNDARY_TYPES`. A plugin solver without it is refused a model that holds a boundary.
- MODFLOW 6 warns when the K tensor is tilted and the thickness of the top layer varies.
- Keys that depend on one another are checked together when the file is read, with one sentence for each rule. Written keys that nothing reads are refused, for example `[solver.time_steps]` without `ats`, `backflag` without `complexity = "specified"`, or `hdry` without `iphdry = 1`.
- `tolerance_flux` and `tolerance_head` of the Boussinesq solver no longer take an empty value. Their default is 1e-9, the value used before.
- `Bounds.timeout_s` also holds for the data sources that named their own wait.
- What a data source downloads goes in `downloads/<variable>/` of the project, or of `[data] folder`, instead of `data/<variable>/`, so it is told apart from the files of the user in `inputs/`. The OCS GE archives go there too, in `downloads/ocsge/`, and `hmp init --example` puts the files it copies in `inputs/`. Rename the `data/` folder of a project to keep its downloads, then run `hmp lock` again if it has a lockfile.
- A boundary class says itself which of its fields vary in time (`per_period`), so a new kind of boundary takes two files of the package. A class that does not say it is refused before the solve. A script that adds one writes `per_period: ClassVar = ()` in it when nothing varies.
- A run made before is solved again when its project is played again, because the new keys enter the key of a solution.
- In the mesh report of a run, `frac_gt_30` and `share_gt_30` are now `share_skewed`, `share_gt_1_5` is `share_uneven`, `n_cells_gt_0_25` is `n_cells_off_middle` and `n_triangles_lt_20` is `n_sharp_triangles`. In `reports.soil_budget.ru_closing`, the names that held 5 % or 10 mm are `rain_minus_bias_mm`, `rain_plus_bias_mm`, `gauge_minus_bias_mm`, `gauge_plus_bias_mm` and `evaporation_shift_mm`.
- In a script, `theme.COLOURS` and the size constants of the figures are replaced by `theme.Style()`, and the options of MODFLOW 6 are in `hydromodpy.solvers.modflow6.options`.
- The parameter pages of the documentation are made again. An explorer searches every key by name, by meaning, by unit or by level, and each key shows an example line, its default, its bounds and the keys it depends on.
- `hydromodpy.run(project)` follows `[run] mode` and `[sites]` as `hmp run` does, and gives back a run, a session, the result of the spin-up or the table of the sites. An argument that only one run can take, such as `on_step`, is refused elsewhere.

### Fixed

- The processes of a calibration leave their standard input free. On Windows, a library loaded during the preparation could wait on it for ever, so `hmp run` with `parallel` above 1 could stay on `prepare` without an error.
- The BD ALTI and OCS GE archives of the IGN are unpacked without their folders. The BD ALTI ones are 131 characters deep, so on Windows the preparation of the DEM stopped on "path not found" unless the data folder was shorter than about 20 characters. The `7z` command is no longer used.
- The start and the end of a run and of a calibration are kept to the microsecond. They were cut to the second, so the last of two runs started in the same second could be the wrong one in `hmp status`, `hydromodpy.api.job.progress` or a list of runs.
- The discharge of a catchment with a stream network is the flow of its last reach, the one a gauge at the outlet sees. It was the flow at the edge of the model, with the water of the margin `site.buffer` takes. The runoff of the catchment goes to the reaches of the catchment only. It was shared with those of the margin. A calibration, a figure and a record read the same series.
- A model with two lakes reads the bathymetry of each one. Only the raster of the first source was read, so the second lake stopped the run on E101. `cutoff_wall_flow` is stored only for a lake that has a cutoff wall: the dry shore of the others gave a small flow under that name.
- `hmp explain` of one entry of a table by name, such as `calibration.targets.streams` or `model.lakes.pond`, no longer stops on a `KeyError`.
- MODFLOW 6 converges with a small Sy under many drains. The backtracking of its `complex` preset kept 1 % of each Newton step once the water table reached the ground, so the run ended with E401 after 500 iterations. It is off with Newton, and `relaxation_theta` 0.7 and `relaxation_kappa` 0.1 damp the solve. The solve is 5 to 9 times shorter in outer iterations on the Nancon.
- `hmp check` refuses a bisection whose targets give no sign, such as `nse_log` (E602). Only the run said it.
- `cma_es` plays its whole budget. The trials left after the last whole generation were not played.
- A calibration whose answer is being solved by another run waits for it. It ended with "did NOT converge". When a run cannot be made, the terminal now says so, and that the search ended by its own rule.
- The table of a campaign has a column `missing` when a source of data did not answer in the mode `prepare`, the terminal says why, and the case is played again by the next call.
- A page or a cut file sent by the BRGM in place of an archive is refused with its words and is not kept (E204). It was saved as the map, and every later run crashed on it.
- An error while a site of a calibration is prepared names the site.
- A calibration can fit a constant drain conductance or well rate by its plain key, `model.drain.conductance`. Only the form with `.value` was read.
- A calibration no longer replaces a map, zones or a record by one value without a word. It is refused with the key that keeps the pattern, `model.K.factor` or `model.soil.capacity.mean` (E101).
- The width of a calibrated value stays inside the bounds of its search. An end that nothing limits stops at its bound and the report says so. When nothing limits either end, the value gets no width and the report says that the data do not place it.
- A soil capacity and the durations of the soil can be calibrated, with bounds such as `["50 mm", "300 mm"]` or `["12 hours", "5 days"]`. The search took mm for metres and days for seconds, so every trial of a capacity was refused and a `transit_time` was wrong without a word.
- The file of a station that a source downloads, such as a Hub'Eau series, is an input of the run: `[[export]] variable = "inputs"` copies it, and a series that changed makes the run solve again. The solution key of a run that reads such a station changes once.
- An export that lists several variables of a run in the mode `prepare` writes the ones that are there. One missing layer dropped them all.
- `map` draws a field without time, such as the ground, on a run that solved nothing.
- A user table no longer turns wrong without a word. A date that reads as day/month or month/day, a text that is no number, an undeclared `-9999` and a table that mixes several series are refused with the line (E201). `01/02/2016` was read as 2 January, a decimal comma as a gap and `-9999` as a head. The records of `[model]` and of a boundary refuse the same dates (E101).
- The soil capacity map is refused when its `[data.maps]` entry has a unit (E101). It is read in mm, so `unit = "mm"` made 100 mm become 0.1 mm.
- A map whose unit is written both in `[data.maps]` and on the property that reads it is refused (E101). It was converted twice without a word, so a K of 20 m/day became 2.3e-4 m/day.
- A DEM, a map or a table served from an address with no suffix, as a WCS does, takes the format its answer names. It was kept as `.bin`, then refused. The error message a map service sends in place of a file is shown.
- `hmp check` refuses a DEM file that does not exist and an outlet outside the DEM. Both passed before and stopped the run.
- A run stopped just after its folder was made no longer stays marked `running`. It ends `stopped`, as at any other moment.
- The menu of the versions of the documentation site works again, each version knows its name, and 66 pages that are online keep their address. `docs/publish.py` writes the root of the site and names a page that a build would lose. The Python blocks of the pages are played by `tests/scenarios/test_doc_pages.py`.
- `import hydromodpy` chooses a PROJ database that reads when `PROJ_DATA` or `PROJ_LIB` names the one of another program. Only the `hmp` command did it, so a script stopped on an unknown EPSG code.
- A negative recharge is refused with a solver that has no evapotranspiration, `boussinesq` or `linear_reservoir`. The model turns it into an uptake, which these solvers dropped without a word.
- A search of K on the mapped streams is refused when an exit of the aquifer keeps its own conductance, a drain with a written `conductance`, a routed stream or a lake. The streams give the ratio of K to the recharge only while the exits follow K. When another parameter moves, the session warns.
- With `drawn_by = "heads"`, the cell under each dam starts a stream again. The heads of the map that land on no cell are counted in the score, and the run says that K reads too high.
- `hmp lock` pins the location file of a station whose chronicle is named by its own path, so `hmp run --frozen` runs. A downloaded DEM is listed in the inputs of the run, with its source and its licence.
- MODFLOW-NWT applies the ratio between the time steps of a period (`tsmult`), which it dropped, and `boussinesq` refuses one.
- A map of contours no longer fails on a field with empty cells.
- `hmp init --example` copies the data the example reads, so the copy plays from anywhere. `hmp run --slurm` keeps `--data-root` in its tasks.
- A phase of a calibration that writes bounds outside the ones of its parameter is refused.
- `distance_mean` is not a number for every empty simulated network. With a mapped network that stood all on the longest descent it gave half that descent, so a calibration could rank the empty network above a real one.
- The `pathlines` export leaves out a particle that never moved. It wrote a line of no length with a travel time of zero.
- A failed run names the folder its solver files are in, and no longer the work folder they were moved from. A run refused because another process solves the same thing leaves no failed folder behind.
- The site takes the name of `[site] name`, in the figures and in Python. It was always `site`.
- `hmp explain` gives the default of each solver when they differ, and the refusal of a key in a list names the keys of its table.
- `hmp install-binaries` stopped on the signed URL GitHub redirects a release download to. A redirect sent by the server is now followed.
- The flow between the aquifer and a lake is read from the budget of MODFLOW, and no longer from the `lak` observation, which gives another connection when a lake has a bank above its stage (MODFLOW issue 3323).
- `linear_reservoir` runs a native recharge step that crosses a stress-period bound. The step is cut at the bound and each piece keeps the rate of its step, and is credited to the period where the piece itself ends. It was refused with "1 rates and 2 durations" before, as a weekly series on monthly periods. A run that worked before gives the same numbers.
- The Docker image installed HydroModPy with `pip --user` under the home of its uid 999, so a container started with another uid (`docker run --user`, `podman run --userns=keep-id`) could not run `hmp`, and a mounted folder had to belong to 999. The package is now installed for every uid under `/usr/local`, `HOME` is `/home/hmp` and open to every uid, the default user is uid 1000 and the working folder is `/project`. A run and its strict replay give the same numbers to the bit under uid 1000, under 4242 and with keep-id.
- The Docker image lacked eight libraries that gmsh loads (libGL, Xrender, Xcursor, Xfixes, Xft, fontconfig, Xinerama, and libgomp), so `import gmsh` failed in the container and `hmp doctor`, which is the HEALTHCHECK of the image, stopped with code 1. They are installed, and the CI now requires `hmp doctor` to pass in the image.
- `hmp run request.json --dry-run` on a calibration request in JSON stopped on HMPY.E000, because the plan read the JSON file as TOML to name its case. The plan now takes the case and the project root the launch takes, from the `[simulation] name` and the project of the configuration.
- A calibration did not bring the index of its project up to date, so `hmp ls` in its folder did not list the promoted run. It is indexed once the session reports are written, by `hmp run`, `hmp calibrate` and `hmp.calibrate`.
- `hmp ls` in a project without an index listed the other projects of the workspace above it, or stopped and pointed to `--disk`. A project, or a folder that holds `runs/` or `sessions/`, has its index built from those folders and is listed, by `-w` or from the cwd.
- `hmp workspace clean` refused a job folder written by `hmp run --base` outside any workspace (HMPY.E002). Such a folder is now cleaned as its own root, never the folder above it.
- With `kind = "dem"` and `kind = "bbox"`, the watershed rasters are cut by one mask of the valid DEM cells instead of six polygon clips. The clips dropped the last row and column of the DEM, so an 8 by 7 km rectangle at 25 m now keeps 280 by 320 cells where it kept 279 by 319, with the same values on the cells both hold. On a 40 by 40 km box the cut fell from 152 s to under a second, and the whole prepare run from 174 s to 7 s. A delineated catchment does not change.
- A calibration given as a document in memory, to `hmp.calibrate`, in a project folder without `project.toml` took `sessions/` for its project. Its scratch stayed in `sessions/.hmp/`, which `status` then listed as an unreadable session, and the promoted run said it belonged to the project `sessions`. A folder made by `mkdir` now works like one made by `hmp project new`.
- A `vertical_profile` mapping handed to `FieldParam` in Python now refuses a key it does not know. The old key `mode`, renamed `kind` in 2.0.0, used to fall back to no profile at all, so K stayed constant with depth without a word. The TOML already refused it. Figure 23 of the groundwater flow theory page drew that flat profile and now shows the exponential decay.
- `dem_correc_type = "fill"`, the default, raised cells that drain off the edge of the DEM. On a 250 m DEM cut to an 8 by 9 km box, the Whitebox fill raised 240 of 1 120 cells by up to 35.6 m, where a fill from the edges raises 57 cells by at most 5.6 m. The fill now runs inside a ring of one cell below the lowest ground, cut away after. On an 8 by 7 km rectangle at 25 m, the cells raised by more than 3 m fell from 3 130 to 5. A catchment from an outlet in a 60 km box or from a polygon with a downloaded DEM kept the same fill. On the small DEM of the geographic regression case, the lowest filled cell went from 87.3 m to 87.0 m.
- `dem_correc_type = "capped_breach"` ends with a fill and had the same defect. On the same 250 m box it raised 239 cells by up to 35.6 m, and 56 by at most 5.6 m inside the ring. On the 8 by 7 km rectangle at 25 m, the cells raised by more than 1 m fell from 6 795 to 421. A plain `breach` fills nothing and is unchanged.
- With an outlet or a polygon, the watershed rasters are now cut on the grid of the DEM instead of by Whitebox clips. A catchment that reaches the edge of its DEM lost the last row and column there, 10 of 23 756 cells on a 25 m tile, and a contour drawn on another grid put the domain up to half a cell off the DEM. A catchment inside its DEM gives the same rasters bit for bit.
- A Hub'Eau hydrometry site given by its 8-character code, such as `J7083110`, is answered by its station `J708311001`. The cache wrote an empty marker for the site code, so the next run read no gauge. The site code now reads its station from the cache. A marker written by 2.0.2 stays until `hmp data remove --variable hydrometry --station-id J7083110` clears it.
- A water balance target counts the land runoff also when streams or lakes route it.
- A water balance target leaves a steady first period out, takes recharge and runoff on the delineated catchment, and counts gauged days instead of gauged periods.
- `session.table()` gives each value in the unit of its key, so `with_calibrated` no longer changes it.
- The points of `[sites.design]` are written in the unit of their key.
- `session.values` keeps the values of every phase on several sites, and a fitted `*.value` key is no longer listed as not fitted.
- `score_network(metric="distance_mean")` gives NaN for an empty simulated network.
- The widths of `nse_seasonal`, `reservoir` and `bfi_error` use the dates of the series.
- `unit` of a climate file source now applies to CSV chronicles. A location file that says another unit is refused.
- `fields.zarr` gives wind, humidity, radiation and soil moisture grids their own unit, and keeps both radiations.
- A frozen run refuses a cached map whose bytes changed after `hmp lock`.
- `require_observations = false` of `[data.flow_state]` keeps the frozen ONDE stations.
- A 1:50K geology department that cannot be read stops the run instead of leaving a hole. A map built before may be partial: set `refresh = true`.
- An edited land cover raster gives a new curve number map.
- A depth of a piezometer is never read from its level.
- A data source added by an entry point can be named in a project.
- `map_3d` and `interactive_map` paint dry and lake cells in grey, follow the log scale, and keep the colour of a category with one class.
- `map_3d` gives the date in its title and refuses `layer`, `solute`, `limits` and `scale` on the surfaces.
- A gauge compared with the outlet discharge is labelled "simulated at the outlet" on every series figure.
- `recession` refuses a run with several gauges and no `station` instead of dropping the measures.
- `network` refuses `visible_flow` on the views that do not draw flowing cells.
- `ensemble_band` draws the measure only when every run reads the same record.
- `fitted_series` draws values in the unit of its label, animations keep their scale bar and update the wells, undated time axes say "day of the run".
- ERA5 `accumulation="hour"` refuses files that are not hourly.
- `catchment_scan` gives a catchment below another outlet its whole area.
- PyHELP recharge NetCDF no longer writes a GeoTransform of the whole DEM.
- `observed_on_periods(how="mean")` now holds month-end and year-end observed records across every step of their calendar month or year.
- Watershed polygon files without a CRS, including projected GeoJSON files read as WGS84, are now read in the DEM CRS with a warning instead of failing during cropping.
- `site.crs` now refuses a CRS that differs from the DEM CRS (`HMPY.E1003`) instead of relabelling coordinates without reprojection, and supplies the CRS when the DEM has none.
- `outside_record = "refuse"` now rejects forcing records that stop inside a stress period or contain a hole longer than one step of the record.
- `reach_network` now raises `HMPY.E1002` when a D8 reach graph contains a cycle instead of falling back to insertion order.
- Two `triangle` meshes built in two threads of one process no longer crash gmsh.
- External mesh engines registered through `hydromodpy.mesh.engine` now run without failing the mesh quality check, using their `declarations` attribute or neutral defaults.
- A mesh read from `[mesh] path` without `river::` groups now matches the traced river network when `[model.boundaries]` defines a `stream` boundary.
- Planner and refinement-zone notes (empty zones, missing CRS, cell sizes clipped to the DEM pixel, skipped families) now reach the user as `UserWarning` messages and remain on `grid.notes`.
- User vector geology maps now provide their contact face family on `regular` and read meshes as documented.
- On a catchment mesh of one cell, a gridded recharge is now the mean over the catchment, not the pixel at its centre.
- The linear reservoir integrates a recharge changed by a script, instead of the loaded record.
- A rate given by pieces must have its unit written.
- Monthly and yearly records now give recharge estimates, formulas and a volume closure.
- A recharge comparison that cannot read a grid is skipped instead of stopping the run.
- A lake cutoff wall now removes the lake cells and the spillway foot downstream of it.
- A table of zone values (`path`) is read from the project folder, not from the current folder.
- `drain = true` no longer crashes when the top layer is pinched out on a cell.
- Lake inflow and withdrawal records now follow `outside_record`, and blank values are ignored.
- Zone cuts that mix metres and percentages and are out of order are refused.
- A lake mover to a reach is refused when there is no stream network.
- A `Kv` that does not cover the active cells is refused.
- `cutoff_wall = { auto = true }` works on a lake in several parts.
- A change in the attributes or the projection of a shapefile now gives a new run.
- A network score over days that hold no complete calendar year is refused, or reads the last step of these days with `state = "last"`, instead of the last step of the whole run.
- `ftps://` without a port connects to port 21.
- FTP delivery creates the folders of the address from the root, also when the login folder is elsewhere.
- A delivery that fails no longer stops the other exports and the figures.
- `deliver_to` expands `~`.
- `hmp privacy <run name>` lists the run; a name that is no run is refused.
- `hmp status` reads a dead run cleaned by `hmp privacy --clean`; cleaning a run being solved is refused.
- `hmp install-binaries` downloads again after an install that was cut short.
- `-o csv` quotes values that hold a comma.
- The concentration of a solute is found when another solute name ends with the same letters.
- `hmp compare` no longer shows options that have the same value written two ways.
- MODFLOW-NWT: a dry cell is a missing value in the series of `[run.points]` and in `on_step`, as in the stored heads. It was -100 m.
- MODFLOW-NWT: a cell that is dry at the end of a `steady` start begins the run at its bottom, not at -100 m.
- MODFLOW-NWT: a side held at one head leaves the inactive layers of its cells inactive.
- `solve` refuses (E407) a model with a part or a boundary class the solver does not read. It was dropped without a word.
- The linear reservoir refuses a model without recharge with E405, and a written `model.initial` head, depth or `"bottom"` with E407.
- Boussinesq refuses `model.drain.cells`, which it could not honour.
- `hmp schema` accepts what a project file may write: a text with its unit, and the short form of a table. An editor underlined every example.
- `hmp lock` takes `--data-root`, so a cache kept outside the project is pinned.
- `[model.recharge]` with `steady_rate` alone is refused on a run with transient periods, which received no recharge.
- The table of results of a campaign carries the SI unit of its parameters into the next sites table, so a project in m/day no longer reads m/s in m/day.
- `hydromodpy.run` on a project with `[sites]` played one run and said nothing of the table.
- `hmp run --resume` on a project with `[sites]` is refused. It was ignored.

### Removed

- `hmp calibrate`, `hmp campaign`, `hmp spinup` and `hmp overview`. `hmp run` is the only command that plays a project, and `[run] mode` in the file says what it does, so the file alone is enough to play the same thing again. Each old command is refused with the line to write. Their options are keys now: `--phase` is `[calibration] last_phase`, `--method`, `--max-trials`, `--seed`, `--parallel` and `--keep` are the keys of the same name (a phase that writes its own `method`, `max_trials` or `keep` keeps it, where the option replaced it), `--partition`, `--time`, `--cpus` and `--memory` are in `[sites.slurm]`. `hmp check` lists the phases of a calibration, and `--inputs` prepares them. In a script, `hmp.calibrate` and `hmp.spinup` do not change, and `hmp.overview` is removed.
- The `whitebox-workflows` dependency and the value `terrain_engine = "whitebox_workflows"`. A project that names it is refused: remove the line. With it goes the limit to glibc 2.35 or newer on Linux.
- The USGS publishes no Intel Mac build of the release 30.0, so `hmp install-binaries` refuses an Intel Mac and says to build MODFLOW and set `HMP_BIN`.
- `hmp data get` is removed and refused with exit code 2. One verb now asks for data: `hmp run` on a document with `[run] mode = "prepare"`, and `[[export]] variable = "inputs"` copies the files the run read. A coarse DEM kept in the workspace, at 250 m for a département, makes such a request take a few seconds.
- `hmp process` and its three processes, `catchment-delineate@1`, `data-request@1` and `domain-build@1`, are removed, with the job directory they sealed. `hmp process` is refused with exit code 2, and `hydromodpy.CapabilityVersionMismatchError` is refused by name. A run in prepare mode does the work of the first two: on the same DEM and outlet it cuts the same catchment polygon, and `[[export]] variable = "inputs"` hands out the same forcing grids and station series. `domain-build@1` has no replacement. A job sealed before stays on disk and is no longer read, and a seal whose `profile` is `job` is refused. The verbs of `hmp data` on the cache move from `hydromodpy.data.request.cache_verbs` to `hydromodpy.data.provenance.cache_verbs`.
- `[workflow] mode = "overview"` and the `[overview]` section. `[run] mode = "prepare"` with `[figures] report = true` writes the same page in the run, under `figures/`, and `hydromodpy.run` no longer returns an `OverviewResult`.
- `hydromodpy_server`, the HTTP layer beside the wheel, is removed with its tests, its route in the Docker image and its how-to page. Every verb it served runs as a command: `hmp run request.json --base <project>` plays a JSON run request, and `docker run <image> run /project/request.json --base /project` plays it in the image. `hmp dev manage` now names `hmp ls`, and an image no longer exposes port 8765.
- `hydromodpy.schema.config_schema.extract_property_schema` is removed. Only `hmp process` called it, to seal the sub-schema of a job.
- The `at` argument of `pathlines.weights`.
- Unused internal names `scoring.score_pair`, `scoring.RunScore`, `scoring.metric_names`, `errors.Interrupted`, `terrain.delineate.stream_threshold_cells`, `terrain.network.open_water_mask`, `terrain.network.scored_cells`, `terrain.network.share_outside`, `terrain.network_extent.parse_extent_duration`, `terrain.network_heads.concat_candidates`, `terrain.routing.cell_centroids_from_mesh`, `terrain.routing.upstream_area`, `terrain.routing.UpstreamArea`, and `terrain.routing.largest_drainable_share`.
- Removed dead fields (`MeshInputs.dem`, `ZoneRegion.label`, `ZoneRegion.source_run`), the unreachable `regular` size-field note, and unused `quality()` arguments (`lines`, `target_size`, `extras`, `MeshQA.size_fidelity`).
- `hydromodpy.model.COLUMNS`.
- `hydromodpy.runs.network.flow_frequency`.

### Numbers

- The discharge of a catchment with streams moves when the mesh has a margin around it, and so do the parameters fitted on it. On the Nançon (steady, `K = 4e-5`), with the bed alone, it goes from 0.851, 0.838 and 0.851 m3/s for a buffer of 5, 25 and 50 % to 0.788, 0.782 and 0.780. The 1 % left is groundwater that crosses the divide, for a recharge plus runoff of 0.792. A run already recorded keeps its series until it is played again. A model cut at its catchment, such as the Chèze reservoir, does not change.
- A cell a stream crosses keeps its drain (`bank_drain`). With a low `bed_K` the water table stood metres above the valley floor there. On the Chèze reservoir (cells of 90 m, `bed_K = 1e-6`) its highest point goes from 12.0 to 0.6 m above the ground, and the lake level keeps the same error (0.303 m). `bank_drain = false` gives the numbers of version 2 back.
- The bed of a stream traced on the DEM lies 0.5 m under the ground (`bed_incision`), so most of the water of these cells now leaves by the bed and not by the drain. On the Chèze reservoir from January to March 2018 (cells of 90 m, `bed_K = 1e-5`), the bed takes 129 L/s in place of 9 and the drain 17 in place of 133, for 146 L/s in place of 142 in all. The share of the bed grows with `bed_K`, 22, 129 and 151 L/s for 1e-6, 1e-5 and 1e-4 m/s, and the total stays between 142 and 151. In the run of 2016 to 2025, read from 2018, the water table is 5 cm lower on average, the lake level keeps its error (0.301 m, it was 0.303) and the network its distance to the map (97 m). `bed_incision = 0` gives the former numbers back.
- A MODFLOW 6 run with Newton and the `complex` preset stops at another point inside its closure, because its iterations are damped in another way. The heads move by 0.03 mm at most on six runs of the Nancon, and the mean head by 0.1 mm on the Naizin of the tests, whose mean storage flow moves by 0.35 % and comes nearer to the value of a tight closure.
- A calibration parameter without a `scale` takes the one of its quantity: log for a conductivity, Sy, Ss, a thickness or a leakance, as in HydroModPy 2. It was linear, so a search of these without `scale` tries other values. Write `scale = "linear"` to keep the ones of before.
- A soil capacity map is read inside the catchment only. It was read over the whole weather cells, so the capacity of a small catchment took in the soils around it: 140 mm in place of 80 mm on a test catchment. A single capacity gives the same numbers as before.
- The Strahler order no longer rises by one on the cell where a stream leaves the DEM. Only these cells change, 6 to 33 of them on five test DEMs. The width of an SFR reach that leaves the DEM follows its order when `width.by_order` is used, so it can change too.
- When several cells of the snap window have the largest accumulation, the outlet goes to the nearest one. Whitebox took the first one in the order of the rows.
- `terrain_engine = "numpy_d8"` with `conditioning = "fill"` gives a filled flat the slope Whitebox gave, about 1e-10 m per cell, in place of the smallest step a float64 holds. The path of the water across a filled flat can change. A hole of the DEM stays a hole, where it was filled. The stored terrain products are computed again.
- MODFLOW 6.8.2 corrects the flow of XT3D with Newton, the default on triangles. Heads moved by at most 6 mm over 23 cases, and the errors against the exact solutions are the same to three digits. A particle released under a water table above the top of its cell starts up to 2 cm lower.
- `aquifer_to_lake` was wrong when a bank connection stands above the lake stage. On a small lake with two banks above its stage the flow was off by 36 %.
- In a Boussinesq run, the constant-head flux of a cell held at a head that varies with time no longer includes a storage term. The budget error fell from 4.75 % to about 1e-3 % on one case and from 32.8 % to 1e-6 % on another. Heads do not change.
- With kind = "dem" (and the new kind = "bbox"), the watershed rasters (watershed_dem, watershed_fill, watershed_direc and their buffer copies) were cut by a polygon clip that dropped the last row and column of the DEM and could miss a valid cell next to a hole. They are now cut by one mask of the cells inside the footprint, on the grid of the DEM. On an 8 x 7 km rectangle at 25 m, watershed_dem goes from 279 x 319 to 280 x 320 cells with the same values on the cells both hold. On a 40 x 40 km box one more valid cell is kept, and the cut falls from 152 s to under a second. A delineated catchment does not change.
- With an outlet or a polygon, the watershed rasters (watershed_dem, watershed_fill, watershed_direc and their buffer copies) were cut by Whitebox clips that set the grid on the box of each polygon. A box past the DEM lost the last row and column of the DEM, so a catchment that reaches the edge of its DEM lost cells: 10 of 23 756 on a 25 m tile at Rennes, where the cut now keeps the 23 756 cells of the catchment on the 269 x 236 grid of the DEM. A polygon whose box is not on the pixel edges of the DEM, such as a contour drawn on another grid, put the domain on a grid up to half a cell off the DEM, 10 m at 25 m and 20 m at 250 m in the tests, and it lost a row and a column too. The rasters are now cut on the grid of the DEM, a cell kept when its centre lies in the polygon. A catchment inside its DEM, on its pixel edges, gives the same rasters bit for bit.
- dem_correc_type = "fill" (the default) raised cells that drain off the edge of the DEM. On a 250 m DEM cut to an 8 x 9 km box, the Whitebox fill raised 240 of 1 120 cells by up to 35.6 m, edge cells included, where a priority flood from the edges raises 57 cells by at most 5.6 m. The fill now runs inside a ring of one cell below the lowest ground, cut away after, and gives the priority flood. On an 8 x 7 km rectangle at 25 m, the cells of watershed_fill raised by more than 3 m fall from 3 130 to 5, and the largest raise from 36.2 m to 4.0 m. A catchment from an outlet in a 60 km box or from a polygon with a downloaded DEM kept the same fill and the same domain. On the small DEM of the geographic regression case, the sum of watershed_fill falls by 554 m over 23 265 cells and its lowest cell from 87.3 m to 87.0 m.
- dem_correc_type = "capped_breach" ends with a fill, and that fill raised cells that drain off the edge of the DEM, as dem_fill_closed_grid_edges did. On a 250 m DEM cut to an 8 x 9 km box, it raised 239 of 1 120 cells by up to 35.6 m. It now runs inside the same ring of one cell below the lowest ground and raises 56 cells by at most 5.6 m. On an 8 x 7 km rectangle at 25 m with its 500 m margin, the cells raised by more than 1 m fall from 6 795 to 421, and the largest raise from 42.3 m to 4.0 m. dem_correc_type = "breach" fills nothing, gives the same DEM with or without the ring, and is unchanged.
- A Hub'Eau hydrometry site given by its 8-character code (J7083110) is answered by its station (J708311001). The cache then wrote an empty marker for the site code, so the next run read no gauge, without a warning. The site code now reads its station from the cache, and a section that loads nothing says so on screen. A marker written by 2.0.2 stays until hmp data remove --variable hydrometry --station-id <site> clears it.
- With kind = "from_polyg_shp" and a DEM file larger than the domain, the DEM is now cut to the box of the polygon grown by its buffer and 500 m before the fill and the routing, the box a provider download already uses. A depression that spilled more than 500 m outside the buffer now spills at the edge of the box. On a DEM of the Finistère at 250 m the run falls from 8.6 s to 4 s and watershed_fill keeps the same values on all 648 cells.
- A monthly Explore2 recharge or runoff in mm/day is no longer divided by the days of the month.
- A CSV climate source with `unit` is converted from that unit (m/day: x1000).
- SHOM series no longer miss 23 hours every 32 days and on the last day. Set `refresh = true` to download a cached gauge again.
- Dates written YYYYMMDD in a chronicle are no longer read as January 1970.
- Residence times (figure and `pathlines`): each particle carries the recharge of its entry cell less what the cell gives back to the surface, shared by the particles that entered there. The exponential law uses the same flow.
- Backward tracking in `pathlines`: weights are read where the water enters.
- Recession line: K and Sy are means over the saturated volume of the catchment, and the stream length counts each stretch once, inside the catchment.
- Off-centre `radial_island` synthetic domains now place `center_y` in north-up coordinates instead of mirroring it north-south.
- `kge` and `correlation` now return NaN (with the usual warning in `kge`) on constant series affected by float rounding, matching `nse`.
- `catch_area` of a multi-row watershed polygon file now measures the union area instead of summing overlapping rows.
- Lumped runs with gridded recharge, and estimates or closures on monthly records, give other values.
- An export `period` takes its last day whole with sub-daily steps.
- A month of `flowing_at_least` or `dry_at_most` counts 30.4375 days and a year 365.25 days, as in HydroModPy 2.
- The flow frequency of a network score covers the period of the score.
- Without a delineated catchment, the runoff share of an inner gauge is over the active cells.
- MODFLOW 6 with two layers or more: the vertical flow follows the real thickness of the top layer. Heads and exchanges move where that thickness varies.
- Travel times of MODFLOW 6 PRT were too long wherever a drain takes a part of the water of a cell. The recharge, the drains and the evaporation now cross the top face of their cell, as with MODPATH, so a particle leaves with the seepage. Example 11 goes from a mean of 6.3 to 1.2 years, for a pore volume over the flow of 1.3 years, and example 06 from a median of 3.0 to 0.8 years. Heads and budgets do not move.
- Boussinesq with the PETSc closures: the budget holds the water dry cells lack as `budget_dry_deficit`, so it closes on the water really pumped, and the run warns.
- Linear reservoir with only steady periods: no storage flux, and the stored depth is the one of the mean recharge of the period.
- A `[model.evapotranspiration]` table that gives no rate, in a project with a negative recharge, no `[data.pet]` and no soil, no longer moves the surface of the uptake. It lowered it by 2 m and took an extinction depth of 2 m only because the table was there. It is now the same as without the table, 0 m and 1 m.

## [v2.0.2] - 2026-12-03

### Added

- `python -m tools.dev regen` writes again every committed file that the code generates and a gate compares: the surface snapshots, the two JSON Schemas of the documentation, the `Numbers` block of the changelog and the layer-matrix page. `--check` lists the stale ones in about three seconds and writes nothing. The gates of these files now name this command, and the gate of `NEW_FIELDS` names the field that lacks its line.
- A HydroModPy installed from its conda-forge package runs the `mf6` and `libmf6` of the conda-forge `modflow6` package of its environment, and downloads only the other solvers. `HMP_BIN` still wins, and a pip install keeps the managed cache, even inside a conda environment.
- `solver.modflow6.runtime.solve_time_limit_s` and `solver.modflow_nwt.solve_time_limit_s` bound each MODFLOW process in seconds: the solve of a run, of a calibration trial, and the auxiliary steady and spin-up solves. Past the limit the process is killed and the solve fails with `HMPY.E402`, exit code 15. MODFLOW 6 refuses it with `mf6_runner = "api"`, which cannot be killed. Unset, nothing is stopped, as before.

### Changed

- A dotted key path, as in `--set flow.param.K.field.value=2e-5`, is read by `tomllib` with the TOML key grammar. A quoted key now takes every TOML escape, such as `\n` or `é`, where only `\"` and `\\` were read. Every path read before gives the same keys.
- A missing `whitebox-workflows` wheel is refused with a `TerrainError`, exit code 15, that gives the `pip install` command, from the default terrain engine and from the hydrography rasters. `hmp doctor` gives the same command. The hydrography step raised a bare `ImportError`, and the engine lookup quoted a `PackageNotFoundError`.
- The lowest declared versions now install together: `rasterio>=1.4.3`, `threadpoolctl>=3.2` and `packaging>=24.2`, which `rioxarray`, `scikit-learn` and `xarray` require, and `jsonschema>=4.23` in the `test` extra.
- A bisection that stops because no trial solved, or because one end of its bracket did not, names the bound and the reason of the failure, where it pointed at a missing `J_signed` component or printed the same point twice.
- A GeoTIFF of a field on a regular grid whose cells are its pixels is written by placing each cell value at its row and column, without one polygon per cell. The file is the same, and the 325,000 cells of a 25 m grid take 0.3 s where they took 16 s.
- The export requests of a run read the native pixel of its mesh once, where each GeoTIFF request scanned the whole mesh again, 0.85 s each on 325,000 cells.
- `--set` merges as an overlay in every verb, as the parameter grammar says. `hmp run` and `Lab.set` replaced a whole table, so the keys the change did not write were lost.

### Fixed

- The trial progress bar of a calibration names the phase it runs, so the phases of one session can be told apart.
- A GeoTIFF export writes a cell with no value, such as an inactive cell outside a clipped DEM, as the nodata the file declares (-9999 by default). It wrote NaN, which a GIS reads as a value.
- On Windows the server writes a path given as text, with backslashes, relative to its root, as it does on Linux. A job whose process died is read as `died`, where reading it raised `BrokenPipeError`.
- `hmp run --set data.types=[...]` loads the families it names. The run kept those of the file, so a fixed recharge rate given by `--set` was replaced by the loaded series without a message.
- `hmp run` takes `--set <key>__delete=true`, `__append` and `__merge`, as `hmp check` and an overlay file do. It refused the key with `HMPY.E100` or `HMPY.E101`, and `hmp check` answered OK.
- `hmp run` takes a file that is valid only with its `--set`, as `hmp check` does. It refused the file before reading `--set`.
- `hmp calibrate --set`, and `hmp.calibrate` of a request with `set`, read a plain number in the unit the file writes, as `hmp run` does. They lost the unit of a value such as `"8.64 m/day"`.
- A plain number keeps the unit the file writes in a text such as `"8.64 m/day"` or `"1 month"`, wherever it is given as a value: `--set`, `HMP_SET_*`, a bound cell or the `set` of a recipe in a `[sites]` project, `load(file, changes=...)`, `Lab.set` and `hmp check --set`.
- `Project.simulate(set=...)` and `Lab.set` build the river network and the spatial supports their changes ask for.
- A url source of a `[data]` section the run does not load is not downloaded.
- `hmp.calibrate` of a document, and `POST .../calibrate` of the server, check the phases on the dates of that document. They read the `project.toml` of the folder when one stood there, so a calibration was refused for dates it declares.
- A catchment polygon (`from_polyg_shp`) in another CRS than the project is reprojected. Its CRS label was replaced and its coordinates kept, so a GeoJSON in degrees stopped the run in Whitebox on a domain of billions of cells.
- `hmp run --set simulation.name=my_run` names the run `my_run`. The run kept the name of the file.
- A depression removal that loses the thread race of Whitebox Workflows 1.3.5 is run again up to ten times, where it stopped the run after three. The retries give the same result.
- A calibration whose only lost trials are infeasible closes `completed`, exit code 0, and its site enters `summary/by_site.csv` of a `[sites]` project. It closed `partial`, exit code 21. A trial whose simulated stream network is empty under `distance_mean` is now infeasible, where it was crashed.

### Numbers

- Under mesh.families.geology = "face", the contacts of a vector geology map were the exact intersections of the zone boundaries. Where a corner of two zones sat inside the edge of a third, a reprojection moved it about 1e-9 m off that edge, and the two contacts along the edge became points and were dropped without a message. On a T of three zones reprojected to WGS84 and back, macOS arm64 kept 1 contact of 3. The contacts of a vector map are now noded on a grid of 1 mm, so each vertex moves by 0.71 mm at most and the T keeps its three contacts. The bands and rings of an analytical support do not change.
- A run with --set, or simulate(set=...), loaded the data families of the file, whatever the change made of data.types or of a section that infers a family. A file that loads a SIM2 recharge, run with data.types without recharge and a recharge of 0.8 mm/day, ran with the SIM2 mean of 1.155 mm/day and said nothing. The families are now read from the configuration of the run, so the rate is 0.8 mm/day. A run without --set, or whose changes leave the data families alone, does not change.
- hmp calibrate --set, and hmp.calibrate of a request with set, read a plain number in the SI unit when the file writes the value and its unit in one text. With K written "8.64 m/day", --set flow.param.K.field.value=2 gave 2 m/s and now gives 2 m/day, as hmp run does, so K was 86400 times too large. A file that writes the unit in its own key, a value in the SI unit, and a calibration without --set do not change.
- In a [sites] project, a bound cell, the set of a recipe, --set and HMP_SET_* read a plain number in the SI unit when the files of the case write the value and its unit in one text. With K written "8.64 m/day", a cell or a set of 2 gave 2 m/s and now gives 2 m/day, so K was 86400 times too large. It holds for the value of a flow parameter and for simulation.time.step_value. A file of a site or of a recipe still replaces the value with its unit. A file that writes the unit in its own key, a value in the SI unit and a plan without such a number do not change.
- load(file, changes=...) in Python, hmp check --set and Lab.set on a draft read a plain number in the SI unit when the file writes the value and its unit in one text. With K written "8.64 m/day", a change of 2 gave 2 m/s and now gives 2 m/day. A file that writes the unit in its own key and a value in the SI unit do not change.
- Project.simulate(set=...) and Lab.set built the river network and the spatial supports of the file, whatever the change made of the mesh or of a flow parameter. They are now those of the changed configuration. A run without changes does not change.
- A table given by --set, or by set= in Python, merges with the table of the file key by key, as an overlay does and as hmp check already read it. hmp run and Lab.set replaced the whole table, so a key the change did not write fell back to its default: a recharge of factor 2 changed with --set 'flow.sinks_sources.recharge={values=[0.8]}' ran with a factor of 1 and now keeps 2. Write <key>__delete = true to drop a table first. A change of one value does not change.

## [v2.0.1] - 2026-12-01

### Added

- Example 12, `12_four_catchments_in_one_project`: four catchments of Brittany in one `[sites]` project, from a table of their outlets, every input from a public API (BD ALTI, BD Topage, Hub'Eau, SIM2 recharge and runoff closed on the gauge by `[data.volume_closure]`). Two recipe files run on each catchment, a simulation that reads K and Sy from columns of the table and a calibration of K then Sy in `lhs_zoom`. `model.toml`, `project.toml` and the recipe file stack with `__append`, and two scripts plan, launch and read the eight cases through `Project`, `Lab`, `RunSet`, `Session` and `Run`.
- The `catchment-delineate@1` process cuts a catchment out of a DEM for an outside tool, with no project and no groundwater model. A job directory gives `dem`, `x_outlet`, `y_outlet` (in the CRS of the DEM) and `snap_dist` in whole metres, and the job seals `watershed.gpkg` (one polygon in one layer), `watershed.tif` (the mask on the grid of the DEM), `outlet.gpkg` (the outlet after the snap) and `catchment.json` (area, outlet, DEM digest, conditioning and engine). It conditions by `fill` and snaps by `window`, the defaults of `[geographic]`, so it cuts the catchment a run with those defaults cuts on the same DEM, and `domain-build` takes its polygon as a mask with no `mask_layer`. Its description is `hydromodpy/schema/processes/catchment-delineate@1.json`, and `hmp process run catchment-delineate <job>` runs it.

- `hmp process` runs the processes of `hydromodpy/schema/processes/` for an outside tool, such as a Galaxy wrapper or a server. `hmp process ls` lists them, `hmp process describe <id>` prints the description that ships in the wheel, and `hmp process run <id> <job>` runs one in a folder that holds `request.json`, seals it and ends with the exit code of its outcome. `--format json` prints `outcome.json`. It serves `catchment-delineate`, `data-request` and `domain-build`, and reads no workspace.

- `hmp run` on a `[sites]` project shows the launch while it runs. On a terminal it draws a bar over the cases with the time left, and one line per running case with the step it is on and, while MODFLOW solves, its stress periods. Without a terminal it prints one line per finished case with the counts and the time left. Each case writes its progress events to `jobs/<stamp>-local/progress/` while it runs.

- `method = "lhs_zoom"` calibrates one parameter with Latin hypercubes in turn, `method_options = { levels = [24, 16] }`. Level 1 covers the bounds of the phase. Each next level covers the range of the trials whose cost stays within the margin of the phase of the best one, widened to the solved trial on each side and by at least one stratum, so a flat bottom such as `Sy` is found with its width. The budget is the sum of the levels (`max_trials = "auto"` counts it), a second parameter is refused by `hmp check`, and the report lists the box of each level under `zoom`. Write the margin as `cost_margin` in the phase.

- A file source of station chronicles that writes no `path` reads the folder of its variable in the workspace, `data/<variable>/`. `[[data.hydrometry.sources]]` with `source = "file"` alone reads `data/hydrometry/`, where `path = "workspace:."` had to be written. A sub-folder still takes `path = "workspace:rea"`.

- A `[sites]` project can read the chronicles of every catchment from one folder written once in `project.toml`, such as `path = "workspace:rea"` in `[[data.recharge.sources]]`. Each case reads the chronicle of its own station there, named `recharge_custom_<code>_<start>_<end>_<step>.csv`, so the per-site overlays that only named a file are no longer needed. `map.complete = "data.hydrography"` can also be written once. `[data.recharge] station` and `[data.runoff] station` name the code of that chronicle when it is not `[site] gauge`, and a column of the site table can fill it, as `"data.recharge.station" = "code_rea"` in `[sites.bind]`.

- `[data.volume_closure]` multiplies the loaded recharge and runoff by one factor F, so their mean matches the gauged discharge, as Abherve (2022, eq. 12) does. It turns on only with `factor` written. `factor = "gauge"`, alone or with `window = { start = "2010-01-01", end = "2020-12-31" }`, computes F against the single station of `[data.hydrometry]` on the days of the window (the simulation window by default) and needs a year of days at least. `factor = 1.12` writes F by hand, with no gauge and no window. A section without `factor` is refused. The run prints one warning with F and how it was set, because PBIAS and KGE beta scored on that window are then no longer independent. `checks.volume_closure` in the manifest, the columns `volume_closure_factor` and `volume_closure_source` of the run table and a line of the run README say whether F was computed or written. The section is refused beside `[flow.sinks_sources.recharge.soil]`, a `recharge.factor` other than 1, a `[data.recharge]` formula, and a calibration of `recharge.factor`.

- `Run.score` and `RunSet.score` score stored runs after the fact, on any window, any metric of the table but the two network distances, and an optional months mask: `runs.score(windows={"y2016": ("2016-01-01", "2016-12-31")}, metrics=["nse_log"], months=[4, 5, 6, 7, 8, 9, 10])`. The pairing is the one of the seal, so `run.score()` with no argument gives back the sealed metrics. `RunSet.timeseries` stacks the series of every run in one table.
- `Run.score_network` and `RunSet.score_network` compute the network criterion of a stored run, with the settings it was calibrated with or the defaults. On a run stored with `[simulation.results.persistence] field_precision = "exact"` they give the numbers a calibration trial computed at the same parameters. With the default `compact` precision a cell at the seepage threshold can flip, and the size of that difference is not measured yet. A set builds the map geometry once for the runs that share it.
- `[sites.design]` draws a plan of experiments: `method` (`sobol`, `lhs` or `grid`), `n`, `seed`, and `parameters.<name>` with `path`, `bounds` and `sampling`. Each point becomes a recipe `p0001`, `p0002`..., its drawn values are columns of `cases.csv`, and a larger Sobol `n` or a new LHS lot keeps the cases already run.
- `hmp.index(ws).score(...)` and `.score_network(...)` score every project of a workspace. The run-set figure `parameter_space` draws two parameters on log axes, coloured by a score. `[[sites.summary.window]]` makes `hmp campaign collect` write `summary/scores.parquet`.
- A calibration phase on a fixed plan (`lhs`, `grid`) reports the correlation and the axis ratio of its best fifth of trials, which shows a ridge between two parameters.
- The how-to page "Plan and score experiments" walks through these entry points.
- A station source of `source = "file"` can name one chronicle CSV, `path = "workspace:recharge_file_NANCON_20000101_20021231_M.csv"`. It is read with the location file of its folder for the one station of `station_ids` or of `[site] gauge`, and that location file is pinned with it by `hmp data lock` and checked on a frozen replay. `hmp publish --package` and the example catalog ship the row of its station.
- `hmp check` takes `--overlay` and `--set`, merged as `hmp run` merges them, so a model and the site file it runs with are checked together: `hmp check project.toml --overlay sites/canut.toml`. `hydromodpy.check` takes them as `overlays` and `set`. A `[sites]` project refuses an overlay and names the recipe or the site file to write it in.
- `Run.hydrographic_network("mesh_constraint")` returns the rivers the mesh carries, one line per chain of river cells through their solver centers. `hmp compare` scores the flowing cells against it beside the mapped networks.
- The `network` table of `hmp compare` now keeps how each row was cut: the field, the active rule, its thresholds, the buffer, the distance rule and, for the mesh row, the contributing area or cell count that traced its streams.
- `[flow.sinks_sources.recharge.soil] method` names the storage law of the soil reservoir: `fao56` (the law so far, the default), `thornthwaite`, `dingman` or `edijatno_michel` (the production store of GR4J). The sealed share, the curve number, the bypass and the transit work the same under each law.
- `[flow.sinks_sources.recharge.soil.snow]` turns on a snow pack melted linearly from 0 to 6 °C, read from `[data.temperature]`. `kc` also takes a table `{low, high, months}` that follows the growing season.
- The soil budget printed by `hmp run --until load_data` now gives, when a gauge is loaded, the `ru` that closes recharge + runoff against the gauge over the run, its range over resampled years and its move under a 5 % bias of the rain or the gauge. Write it as `ru`, then calibrate K and Sy with it fixed. A calibration phase with `regime = "soil"` does the same without a solver and freezes `ru` for the phases after it.
- `[data.etp] formula = "oudin"` or `"hamon"` computes the ETP from `[data.temperature]` instead of loading it. Every reader of the ETP receives it.
- `[recharge_estimates]` runs the recharge methods of ESPERE (BRGM) on the loaded data before the solver: Turc, Guttman and Zuckerman, Kessler, the Wallingford, Chapman and Maxwell and Eckhardt baseflow filters, the water table fluctuation, and the factor that would scale the run's recharge onto the gauged volume. None enters the model. The run prints them beside its own recharge and writes the table `recharge_estimates`. The figures `recharge_estimates` and `water_balance_loop` read it.
- `[data.impervious]` gives the soil reservoir its sealed share cell by cell, from OCS GE of the IGN (`source = "ocsge"`, `year` pinned), from the built-up class of ESA WorldCover (`source = "worldcover"`), or from a file. `[data.curve_number]` does the same for the curve number from a file such as GCN250. Each cell reads the mean inside the catchment, in place of `impervious_fraction` or `curve_number`, and writing that value beside its map is refused. On the Nancon the sealed share is 3.95 % with OCS GE 2023 and 2.39 % with WorldCover 2021.
- `[data.recharge] formula = "turc"`, `"guttman_zuckerman"` or `"kessler"` gives a steady run its recharge: the mean over the complete years of the run of the yearly formula on the basin rain. A transient run is refused, since no share of the year is invented.
- `[recharge_estimates] soil_methods = "all"` runs every soil law on the run's forcing, and `compare_loaded = true` loads `[data.recharge]` and `[data.runoff]` (SIM2 for instance) beside a soil run for the comparison only. Their monthly recharge and runoff, the run's and the weather go to `recharge_estimates`, drawn by the new figures `recharge_signals` and `recharge_regime`. `hmp run --until prepare_solver` writes them without a solve.
- `[flow.sinks_sources.recharge.soil] infiltration_ratio` sends only that share of the water leaving the soil to the aquifer, the RIPE of ESPERE; the rest runs off on the same day and reaches the discharge through the runoff of the run. 1, the default, changes nothing. The soil budget of `hmp run --until load_data` prints the ratio ESPERE takes from the gauge, the lowest yearly Wallingford baseflow index, for the user to copy: 0.70 on the Nancon over 2015-2020. `[data.infiltration_ratio]` gives it cell by cell from a file, or from OCS GE with one ratio per cover written in the section; HydroModPy ships no value per cover.
- `[data.curve_number]` builds the curve number from a land cover: `source = "ocsge"`, `"worldcover"`, or `"land_cover"` for a raster of a named legend (`cci`, `worldcover`, `clc`, or `custom`). Each class goes to one class of the ESA CCI legend and reads its GCN250 row (Jaafar et al. 2019) on the hydrologic soil group the section writes, a letter or a HYSOGs250m map. Sealed and built-up classes stay out, left to `[data.impervious]`; any row can be overridden under `classes`. On the Nancon with group C, OCS GE 2023 gives 74.2, WorldCover 2021 76.8, the GCN250 map itself 78.5.
- The OCS GE department archives now sit once per machine in the user cache, shared by the sealed share, the infiltration ratio and the curve number. A soil map larger than the catchment, such as the global GCN250, is now read only over the window of the forcing grid.
- A run scores `bfi_gap`, the baseflow index of the simulated discharge minus the one of the gauge, both by the Wallingford filter on the same days, and a calibration may weigh `bfi_error`, its absolute value, beside a fit such as `nse`. It asks whether the stream is fed by its aquifer in the share the gauge shows, and is blind to volume and timing. It reads daily discharge only: a monthly run leaves `bfi_gap` empty, and the criterion is refused outside a transient run with a daily step.
- `[flow.sinks_sources.recharge.scenario]` replaces the loaded recharge by its mean year, with dry years put in a row, to test a sequence of droughts.
- `source = "explore2"` reads a DRIAS Explore2 file of projected recharge or runoff under `[data.recharge]` and `[data.runoff]`.
- `hmp example add` takes several ids (`hmp example add 00 07 08`) or `--all`, and `hmp.example(["00", "07"], add=True)` or `hmp.example(add=True)` does the same from Python. Every id is checked before the first download. The catalog now ships the twelve examples 00 to 11: `python -m tools.dev examples manifest` takes every folder `NN_name` of `examples/projects/` that holds a `project.toml` and a `README.md`, so a new example needs no code. Under `--format json` the command writes one row per example, schema `hmp.example.add.v2`, with the new field `example_id`.
- `hmp catalog gc --solver-files-days DAYS`, and `Project.gc(solver_files_days=...)`, removes the `solver/` folder that `keep_solver_files` kept in the sealed runs older than DAYS. The rule is off by default, so the folders stay unless it is asked. The seal never lists them, so the run reads the same without them. On a daily run such a folder can weigh 5.6 GB, beside 195 MB for its `fields.zarr`.
- The Parquet views of the index (`timeseries`, `budgets`, `mass_balance` and the Parquet `metrics` and `provenance`) now read the kept trials of the sessions too, each row by its `sim_id`.
- `read_workspace_runs`, which reads the runs of several projects without any index, now gives `label` and `rule_version` for each run, computed on read as the index does.
- The sidecar of a sealed share, an infiltration ratio or a curve number built from OCS GE now gives the editions read, one per department, in `product_version`.

### Changed

- `hmp run project.toml` and `Project.launch` write `summary/` once a launch that runs to the end has completed a case, as `hmp campaign collect` does, and say where. A summary that cannot be written is logged with the reason, and the launch keeps its outcome.
- The map of `summary/` fills the catchment of the best case of each site with the colour of its score, under its outlet.
- `LaunchReport` and `StatusReport` print as a title and one line per case at the Python prompt.
- Among the chronicles of one station with the same dates in a folder, the one with the finest step is read, its step read in its first dates. A daily and a monthly chronicle of the same dates were refused.
- A folder that holds several chronicles of one station reads the one whose dates, in its name, cover the run, and among several that cover it the one whose dates are exactly those of the run. It refused every folder with two chronicles of a station. A tie, or no chronicle that covers the run, is still refused with the names of the files.
- A table that switches a process says so with `enabled = true` or `enabled = false`, and writing the table no longer switches it on. The key is required in `[flow.bc.<id>]`, `[flow.sinks_sources.recharge]`, `[flow.sinks_sources.etp]`, each well, lake, stream network and flow barrier, and the `cutoff_wall` of a lake. The steps of `[geographic]` that are off by default, `river_network`, `enforce_lakes`, `crossings` and `bed_regularization`, write it as soon as their table writes another key. A file written before reads with the meaning it had, on for a boundary and off for a geographic step, with one warning per table that names the line to write. `hmp doctor --fix-config` writes it in the first file of the `base_config` chain that holds the table, and a sealed run replays without a warning. The register of changes gains a fourth shape of row, `key` with `old_value`, for a key that became required.
- The tables that an empty form switched on write `enabled` too: `[flow.sinks_sources.recharge.soil.snow]`, `[flow.sinks_sources.lakes.<id>.bed_reconstruction]`, `[mesh.lake_refinement]`, `[calibration.outputs.<name>.model.extent]` and `[recharge_estimates]`. `enabled = false` keeps the table in the file and reads it as absent. `[mesh.lake_refinement]` refused the key until now, because the table alone was the switch. A file written before reads with `true` and a warning, as above.
- Every file that is run writes `[workflow] mode`, `simulation`, `calibration` or `overview`, and no section chooses the workflow any more. A calibration file that inherits a project file writes its own mode. A file written before reads the mode its sections imply, with a warning that names the line to write, and `hmp doctor --fix-config` writes it in the file that is run. A file that takes from its base a mode its own sections contradict, such as a calibration file under a project that says `simulation`, runs that mode and is told so. The examples, the scaffold of `hmp workspace init` and the validation cases write their mode.
- MODFLOW 6 runs with `FORT_BUFFERED=TRUE` in the environment of its process, so the Intel Fortran release binary buffers what it writes. On a Windows server a daily model of 28 545 cells went from 6.7 s to 0.38 s per simulated day alone, and from 11.5 s to 0.37 s eight at a time. The head and budget files are the same byte for byte. The observations of lakes and SFR reaches are now written in binary, `<model>.lak.obs.bin` and `<model>.sfr.obs.bin`, because the buffer garbles the CSV MODFLOW 6 writes. A model that still writes an observation CSV runs without the buffer, and a `FORT_BUFFERED` the user set is kept.
- The prepare phase of a `[sites]` launch runs once for the cases whose files differ only by their name and the values `[sites.design]` draws. A plan of 300 points on one catchment is prepared once instead of 300 times, which took 6 hours on that server. The other cases share its outcome, journaled as a `prepare_end` that names it in `like`.
- A recharge period with the same rate on every cell is one `CONSTANT` line of the MODFLOW 6 input. A daily run of 34 years no longer writes 12 418 binary files and 2.7 GB of recharge per run.
- The MODFLOW progress bar moves by a thousandth of the run at least, so a long chronicle writes 1 000 progress events instead of one per stress period.
- The period edges of an hourly or daily window are built in one call instead of one by one. A daily window of 34 years takes 7 ms instead of 87 ms, the edges stay the same, and the dry run of a 300 point plan went from 55 s to 34 s.

- The index no longer stamps the `logs/` and `.hmp/` folders of a run, and reads a seal again only when its folder moved. The pulse a live run writes every 30 s made every read of the project write the index again. `Catalog.cases` now reads the status and the pulse of a live case on the disk.

### Fixed

- `RunSet.to_dataframe` gives the metrics of its runs, where every metric column was empty: the parameters carried their run id as a UUID and the metrics as text, so the join found nothing. It also names each run in a `name` column, the case of a `[sites]` project.
- `Project.best_runs` names the recipe of the best case of each site, and the site of the best case of each recipe.
- A steady calibration phase runs on a model that starts its transient from a steady solve, `[flow.ic] kind = "steady_state"`, which the soil reservoir needs. The phase was refused before any solve, since that start is refused under a steady regime. The phase now drops it, as a steady solve needs no start.
- The site table and the recipe table that `[sites]` names travel with their project: `hmp publish --package` and the example catalog now ship them beside the TOML files. A table outside the root of the project is refused, since it would not travel.
- A forcing record of one value per calendar month or year holds each value over its own month or year, wherever it is stamped in it. Stamped on the last day of each month, each value was held over the next month under daily stress periods, and the first month was refused as not covered. The last value of a monthly record now covers its whole month, where its last day was refused.
- The `cost_profile` interval of a calibrated value says it reaches a bound of its range when no solved trial lies beyond that end. This holds for a search drawn over the whole box (`lhs`, `lhs_zoom`, `random_search`, `scipy_de`). It said so only for a trial exactly on the bound, which such a design never has, so a band running to a bound was reported as closed. A local search keeps the old rule.
- A `[sites]` project with one site accepts a site key written in the project file itself, such as the path of a station folder, so a plan on one catchment needs no `site_overrides/` file. With several sites the key is still refused, since every catchment would read the same value.

- A folder that holds two chronicles of one station, such as `recharge_file_NANCON_..._M.csv` and `..._D.csv`, now stops the run and lists them. The loader used to read the first name in alphabetical order without a word. A chronicle of `NANCON_REA` is no longer taken for one of `NANCON`: after the id, a name holds nothing, a step, or two dates and a step.
- A network calibration whose best trial matches the map exactly, so that `D_so = D_os = 0`, now seals that trial. The parts of the cost the trial could not define, such as `D_so_over_D_os` or `catchment_mismatch` on a domain with no delineated catchment, are written `null` in `checks.calibrated_by.components`, where the seal refused the run before.
- `hmp check` now names, before the solve, the particle figures (`particle_tracks`, `residence_time_distribution`) a run without particle tracking will skip, and each map whose `pathlines` overlay will be drawn empty. Only the `pathlines` export was named so far, and a `[transport.modflow6_prt]` table with no transport entry in `[[simulation.process]]` went unnoticed until the end of the run.
- A `source = "url"` file whose address has no suffix, such as a WCS `GetCoverage` request, now takes the suffix the server names in `Content-Disposition` or `Content-Type`. It was cached as `.bin`, and Whitebox refused to read it as a DEM. The CRS stamp on a Whitebox output is skipped when the file already holds that CRS: rewriting it made Whitebox fail to read back some GeoTIFFs it wrote, such as a DEM served by GeoServer, on the first run of a project.
- The relief shade of a map now stops at the active cells. On a catchment with a concave outline it used to leave grey streaks across the bays, outside the mesh, and it shaded the inactive cells of the border.
- `hmp publish --package` and the example catalog now ship every data file a TOML names, wherever the key sits. A catchment polygon (`[geographic.catchment] polyg_shp_path`) and a file read by a boundary condition, such as the sea level of example 05, were left out, so the copy failed on a missing file. A shapefile now travels with its `.shx`, `.dbf`, `.prj` and `.cpg`; example 00 shipped its stream network as a lone `.shp`.
- A grid of `data/` that a larger one contains is no longer removed when a sealed run or a lockfile cites it. The skip of an identical run and `hmp run --frozen` failed once an enclosing catchment was fetched. `hmp data prune` removes the smaller grid once nothing cites it.

### Numbers

<!-- numbers:begin -->
- With depth_model kind = "flat_substratum", the aquifer bottom of a DEM pixel without data was set 1 m under the no-data value, so it stopped being read as no data. A mesh that samples the bottom (triangle, voronoi, a regular grid resampled from the DEM) blended it with the flat elevation on the cells next to the mask. With domain_extent = "watershed" these are the cells of the catchment edge: on a 31 km2 catchment at a flat bottom of 15 m, 768 of 779 edge cells had a bottom between -800 and -9 891 m, a column 100 times thicker than the 76 m of the others. A no-data pixel now keeps the no-data value and every sampled cell gets the flat elevation. A constant_thickness model and a regular grid on the DEM pixels do not change.
- map.drawn_by defaults to "crossing": the mapped network is drawn on the cells as the data gives it, the rule of the paper, still cut to the catchment. It defaulted to "heads", which kept only the stream heads of the map and drew the rest down the model's own descent. A calibration with no pin on the protocol follows 1.4, which differs from 1.3 by this rule alone. A pin on 1.3, or map.drawn_by = "heads" in the network output, gives the heads rule back. A run that sealed no network output draws its network figures by the crossing rule too. A file of edition 2.0 that writes no drawn_by moves with it, at the request of the owner, so its K and costs change wherever heads and crossing draw different cells.
- On a mesh whose faces follow the lake shores but leave the ring open somewhere (an arm narrower than a cell, a wall that leaves the shore), a lake owns the cells its polygon covers for more than half of their area, each cell whole. It owned every cell the polygon touched, so a ring of land cells one cell wide joined the lake and had its top carved under the highest stage of the abacus. On a reservoir of 200.3 ha whose shore the faces cover at 99.45 %, the lake goes from 1 256 cells and 296.3 ha to 885 cells and 201.3 ha, and the cells it leaves keep their terrain and get their drain back. A mesh that closes every shore, and a mesh without lake faces, do not change.
- A forcing record of one value per calendar month or year was read as the rate from its date to the next date. Stamped on the last day of each month, as an export of monthly means often is, each value was held over the next month under shorter stress periods: under daily periods, the January value fed February and the days of the first month were refused as not covered. The last value also stood for the median spacing of the dates, 29.5 days for a monthly record, so the 31st day of its month was not covered. Each value of a calendar record now holds its own month or year, wherever it is stamped in it. A daily record, and a monthly record stamped on the first day under monthly periods, do not change.
- A recharge or soil ETP period with the same rate on every cell, such as the recharge of one station spread over the catchment, is written to MODFLOW 6 as one CONSTANT line with 16 significant digits. A chronicle of 64 periods or more wrote it in one binary file per period, read at full precision, so its rates move by at most 2 units in the last place: 4.4e-16 in relative terms, on 3 288 of 12 418 daily rates. A daily run of 34 years on 28 545 cells writes 2.4 MB of input in 25 s instead of 2.7 GB in 84 s. A shorter chronicle and a rate that varies over the cells do not change.
- The observations of the LAK and SFR packages of MODFLOW 6 are written in binary and read at the double precision of the solver. They were written as CSV text with 10 significant digits, so a lake stage, a lake flow or a reach flow moves by at most 5e-10 in relative terms. The files are lake.lak.obs.bin and model.sfr.obs.bin instead of .csv. The CSV form came out garbled once MODFLOW runs with FORT_BUFFERED.
<!-- numbers:end -->

## [v2.0.0] - 2026-11-20

### What to do when you update

- A run or a session stored by a pre-release (2.0.0a5 and earlier) is refused. Run it again with this version.
- A file with a key that only a pre-release wrote is refused. The message names the current name of each such key the file holds. This version does not rewrite the file, so edit it with that list. `hydromodpy/config/prerelease_forms.txt` holds the forms.
- `hmp doctor --fix-config` still rewrites the keys that load with a warning.
- The `[display]` keys `figures`, `overrides`, `preset`, `cmap`, `backend`, `show`, `save` and `time` are refused, each with what to write. Write one `[[display.figure]]` table per figure, with its options as panel fields, and `theme` for the look. `dpi` now defaults to 300.
- A figure name of a pre-release, such as `piezometric_map` or `seepage_map`, is refused with the request that replaces it. The page "Figure requests" of the reference lists the 73 former names.
- A run sealed before this version still opens and draws with `run.figure(...)`. Its sealed config is refused when it is validated or replayed, so run the file again to replay it.
- `hmp export --regen figures` skips a figure that a pre-release recorded and gives the command that draws it now.
- A Python name or an hmp command that left is refused with the call that replaces it. tests/unit/architecture/surface/removed_names.tsv lists them.
- If you come from version 1, read `docs/source/guides/move/from-v1.md`. The keys and commands that moved are listed in `docs/source/reference/changes.md`, "What changed in the TOML".
- A file that does not say which calibration protocol it wants follows protocol 1.3.
- A run written by an earlier version keeps its label. A [[bug]] row of hydromodpy/schema/changes.toml labels exploratory only the runs whose quantities it names.
- `[[export]]`, `[[sites.export]]` and `[sites.summary]` name what they read with `variable`, the key `[[display.figure]]` writes, one name or a list. A file that writes `variables` still loads with a warning, and `hmp doctor --fix-config` rewrites it. `run.export` and `hydromodpy.export` take `variable=`.
- A second run of one name is `<name>_v2`, not `<name>.v2`. A folder `<name>.vN` of an earlier build still opens under its name. `[simulation] name` cannot end in `_v<N>`, and a file `calib_v2.toml` names its run `calib-v2`.
- The IGN DEM is two sources. `source = "bdalti"` fetches the 25 m BD ALTI and `source = "rgealti"` the RGE ALTI at 5 m, or 1 m with `resolution_m = 1`. A file that writes `source = "ign_geoplateforme_dem"` with `dataset` is refused, and `hmp doctor --fix-config` rewrites it.

### Added

- The HTTP server sends a file of a project with `GET /v1/<org>/<project>/files/<path>`, the path an answer gave: an export, a saved figure, a report or a tar from `publish`. A folder, an absent file and a path or a link that leaves the project are refused.
- `[flow.param.<id>.field_vertical_profile]` takes `depth_at = "top"`, `"middle"`, `"base"` or `"surface_then_base"` (the ground for the first layer, the base for the others), the depth at which each layer reads its profile, the middle by default as before. An exponential profile takes `characteristic_depth_high`, `ground_low` and `ground_high`: its decay length then goes linearly with the ground elevation from `characteristic_depth` to `characteristic_depth_high`, for a weathered zone that thins under the hills.
- `hmp.Lab("project.toml")` builds a model in memory one step at a time. `lab.advance()` plays a step, `lab.state` shows the objects built so far, `lab.steps` shows which steps are built, stale or pending, and `lab.set(K=5e-5)` changes a value so that only the steps that read it play again. `lab.force` puts an object the configuration cannot say, such as a mesh built by hand, and `lab.release` takes it back.
- `hmp.Lab(run)` opens a run from `hmp.open`, sealed or with its facts, in the lab, with the configuration the run kept. It builds nothing until `lab.advance`, and `lab.run` writes a new run in the same project.
- `hmp.run` and `Project.simulate` stopped from `setup_process` up to before `prepare_solver` now give a partial run instead of `None`, which `hmp.open` reads too. Its new `Run.steps` lists the steps done, and reading a field from it says how to resume.
- A how-to page, Run step by step, shows a run played by windows with a figure before the solve, and a run played again that gives back the run already done.
- `when = "after:prepare_solver"` and `"after:run_solver"` are accepted for a figure whose data is stored by then, such as the topography of a backend that builds a cell column. A figure asked earlier than its data is refused at the check, with the first step that fits.
- `hmp.Lab({...}, base=folder)` reads the dict as `hmp.Project` does, and keeps it as a draft when a section is missing, such as `[simulation]`. `lab.set` adds the sections one by one and plays the steps again from the start. `lab.advance` names the step and the section a draft lacks, `lab.run` and `lab.write_config` list what is missing, and no `Project` run starts from a draft.
- `lab.run()` keeps the solve of the lab when `run_solver` is up to date and nothing is forced, instead of solving again. The seal, the stored heads and the solve count in `profile.json` are those of `hmp.run` with the same changes. A project that keeps its solver files solves again.
- `lab.capture` records the local variables of a function while the model solves, `lab.run` keeps the model as a stored run, and `lab.write_config` writes the configuration with your changes. The lab plays in memory up to `run_solver`, and a run is refused while an object is forced.
- An input file can be named in the data folder of the workspace. `path = "workspace:regional_dem_aber.tif"` in `[[data.dem.sources]]` reads `data/dem/regional_dem_aber.tif`, and `path = "workspace:."` in `[[data.hydrometry.sources]]` reads the station folder `data/hydrometry/`. The folder is the role of the key, and the parameter reference gives it on the card of each key that accepts the form. A relative path still reads from the project root. The frozen `config.toml`, `config.resolved.toml` and the inputs of `manifest.json` write every file of `data/<role>/` in that form, and they follow the data folder that `[workspace]` gives.
- `when = "session"` draws a figure when a calibration session ends, into `sessions/<s>/figures/`. `when = "after:extract"`, `"after:derive"` and `"after:export"` draw during the run into `runs/<run>/figures/`. `hmp.show(ref, what="figure", name=...)` draws a variable or a preset on a run, a session or a set of runs.
- A figure is asked by the name of a variable: `run.figure("recharge")`, `run.figure("recharge", type="series", station="zone:catchment", cumulative=True)`. `[[display.figure]]` draws figures at the end of a run, and `[display.presets.NAME]` names a request of your own. `run.figure(..., data=True)` and `hmp show --figure NAME --data DIR` give the tables behind the figure, and `--engine` names the engine.
- The variable `travel_time_to_exit` maps the time the water of each cell takes to reach the end of its pathline, in years, for a run that tracked particles. Each recorded position of a pathline gives a sample, a cell takes the mean of its samples, and a cell no pathline crosses is interpolated from its neighbours. With backward tracking the value is the age of the water. Draw it with `run.figure("travel_time_to_exit", overlays=["outline", "network", "seepage", "pathlines"])`. The `pathlines` overlay draws 250 lines at most. The `particle_tracks` figure takes `variable`: it then draws the map of that variable under thin dark lines, as in `preset = "particle_tracks"`, `variable = "travel_time_to_exit"`, and a figure drawn by a Python function receives `variable` when its signature declares it.
- A section of a water table fills the saturated zone and the unsaturated zone, draws the land surface and the water table as one thick step per cell crossed, on any mesh, and frames them closely when the aquifer is deep. It marks the seepage cells of its period on the land surface, and its title gives the period, the way the line runs and the vertical exaggeration. A section is drawn flatter than a map. The overlays `seepage` and `pathlines` draw the seepage cells and the particle paths over any map, and `lake`, `wells` and `seepage` follow the `time` of the panel. The `particle_tracks` figure draws the seepage and pumping cells where the paths end, takes `time`, and colours each line along its way by the age of the water, from its release to where it leaves the aquifer. The lines released outside the catchment are thin and grey, and beyond 350 lines of a kind one in n is drawn. A log colour bar that spans more than two decades labels its decades only.
- A site file placed on top of a shared calibration file names its own case. The case of a calibration is now named by the first `[simulation] name` met from the file that is run down to the file that writes `[calibration]`. Before, only the file that writes `[calibration]` could name it, so several site files on one shared calibration all took the same case and piled up as `.v2`, `.v3`.
- A calibration on the stream network reads back in full. `hmp show` on its session writes the value of each parameter at the best trial of the phase that moved it, with its unit, and names the calibrated variable `network` where it said `discharge`. The session report draws `network_agreement` and `downslope_distance` for the best run. The page of a promoted run gives its calibration cost, and `run.table("calibration")` or `hmp show RUN --table calibration` lists the parts of that cost, such as the two distances. A map of `network_agreement`, `downslope_distance` or `simulated_active_network` that lists no overlay leaves the mapped reaches off, because they covered the cells.
- A run on Windows no longer stops with `HMPY.E000` and a bad file descriptor when it writes a durable JSON document such as `outcome.json`. The write flushed the staged file through a handle opened for reading, which Windows refuses. The handle is now opened for writing.
- `hmp run` on a calibration file draws the figures its `[display]` asks with `when = "session"`, such as `root_search`. Only `hmp calibrate` drew them, so the same file gave fewer figures by `hmp run`, with no warning.
- The `bdtopage` source downloads again. The Sandre service stopped serving the GeoPackage pages the source asked for, so every box that was not in the cache failed. The pages are now asked as GeoJSON, which gives the same reaches, geometry and values, and a page that is not in Lambert-93 is refused.
- A run exports the tracks of its particles as the vector layer `pathlines`: one line per particle that moved, with its travel time in years (`travel_yr`), as a GeoPackage or a Shapefile. `[[export]] variables = "pathlines"`, `run.export("pathlines")` and `hmp export <run> pathlines` write it.
- `lab.read("head")` reads a variable of the solve of a lab, before any run is written: the water table of every cell, the discharge of the catchment, the saturated thickness and the release per cell. It solves first when the model is stale. The solvers answer `head` on every cell for it, through the port a calibration trial reads, on MODFLOW 6 and MODFLOW-NWT.
- At the Python prompt, the objects of a lab and of a run print a short summary and no longer their arrays: `lab.state`, its mesh, model, properties, geometry, flow, domain, catchment and configuration, and `run.mesh`. A mesh says how many cells it has, its area and its extent, whether its cells form a regular grid and where its arrays are. The mesh of a lab and the mesh of a run answer the same calls: `n_cells`, `cell_centers()`, `cell_areas()` and `structured_shape`.
- A map and a section take `limits = [low, high]`, the colour limits in the unit drawn. Values beyond take the end colours, and the colour bar is pointed on that side. A map takes `line`, the trace of a section, and draws it dashed. A water-table depth map uses a pale `jet`, blue for a shallow water table and red for a deep one. The `seepage` overlay fills its cells in black, and the `pathlines` overlay draws every line up to 2000.
- A variable can now be drawn as a section, against another variable, as a distribution or by group, with `type=`: `run.figure("head", type="section")` cuts the layers along a line from the outlet, `run.figure("topography", type="xy", variable=["topography", "watertable_depth"])` plots two fields cell by cell, `run.figure("discharge", type="distribution", station="GAUGE", cumulative=True, observed=True)` gives the flow duration curve, `run.figure("budget", type="groups", station="zone:catchment", reduce="mean")` draws the mean budget as bars, and `run.figure("discharge", type="groups", by="month", station="GAUGE", observed=True)` draws the monthly regime as boxes. Use a station of your run in place of `GAUGE`.
- The interactive engine draws the frames `map`, `series` and `volume` as an HTML file that loads plotly.js from a CDN, up to 100 000 cells. Try `run.figure("watertable_depth", engine="interactive", save="depth.html")` or `hmp show RUN --figure watertable_depth --engine interactive --to depth.html`.
- The frame `volume` draws the block of a variable in 3D, with `type="volume"`. It has the interactive engine only.
- Five derived cell fields are variables like the others: `simulated_active_network`, `network_agreement`, `downslope_distance`, `depression_fill_depth` and `package_cells`. `run.figure("package_cells", reduce="max")` maps the boundary package that acts in each cell, and `run.figure("simulated_active_network", type="series", station="zone:catchment")` gives the share of the catchment that flows. `type="table"` prints the `simulation.*` columns with their labels, and `against="<run name>"` on a map draws the difference to another run of the project.
- `run.figure("simulated_active_network")` now draws the map of the variable of that name, which is what a name that both paths know does. Its old options are refused with the list of panel fields. `network_agreement` and `downslope_distance` follow the comparison the run scores (seepage and closure, no visible flow), so they give the counts of `seepage_network_confusion_map`, while `simulated_active_network` keeps the visible flow of the sealed output. A trials panel never mixes two phases, takes the cost label of its phase and says how many trials it shows out of how many the session ran.
- Five presets and twelve special figures are drawn by name. The presets are `hydrograph`, `residuals`, `water_budget`, `watershed_id_card` and `network_expansion`, and a preset has holes you fill with the panel fields it lists: `run.figure("hydrograph", variable="stage", station="lake:1")` or `hmp show RUN --figure hydrograph --opt station=NANCON`. The specials are `sfr_longitudinal_profile`, `observed_network_heads`, `network_comparison`, `flow_directions`, `recession`, `residence_time_distribution`, `particle_tracks`, `lake_abacus_comparison` and `ensemble_band` (a set of runs), and `calibration_progress`, `calibration_landscape` and `root_search` (a session). A special takes only `station` and `time` when its function declares them, and a subject of another kind is refused with the kind expected.
- These names are now also presets or variables, so `run.figure(name)` and `hmp show --figure name` draw the new figure: `hydrograph`, `residuals`, `water_budget`, `watershed_id_card`, `recession`, `residence_time_distribution`, `particle_tracks`, `sfr_longitudinal_profile`, `lake_abacus_comparison`, `ensemble_band`, `calibration_progress` and `calibration_landscape`. An option of the old figure (`normalize`, `log_y`, `figsize`...) is refused with the fields the new one accepts and what to write instead when one replaces it. A score line of a series panel on dates now writes the scoring window under the axis.
- A calibration session is drawn from its trials: `session.figure("trials.cost", type="series")` gives the cost against the trial number, and `session.figure(request={"variable": ["trials.parameter", "trials.cost"], "type": "xy", "facet": "parameter"})` gives one panel per searched parameter, on a log axis when the parameter was searched in log space.
- `[display] theme` names the look of the figures (`default`, `print`, `dark`). It replaces `preset`, which is refused. A figure drawn without `theme` takes the one of the `[display]` the run was sealed with.
- `config.resolved.toml` writes `edition`, the set of defaults the run used, `"2.0"` today. A resolved file without it reads as edition 2.0. A file may write `edition` at its root, and a value this version does not serve is refused with the editions it serves.
- The register of changes is listed on a generated page, `docs/source/reference/changes-register.md`, one table per kind of row.
- `python -m tools.changes_changelog` writes the `Numbers` block of `CHANGELOG.md` between two comments from the register, and exits with 1 when the block differs.
- `tools/docs/snapshots/fields-2.0.0.json`, so the page of TOML changes compares that snapshot with the tree.
- `[solver.modflow_nwt]` and `[solver.boussinesq]` take `wall_clock_limit_s`, the wall-clock budget of one trial of a parallel calibration, as MODFLOW 6 does with `[solver.modflow6.runtime] mf6_api_timeout_s`. Unset, a trial keeps the built-in 14400 s.
- A flow adapter declares `face_flow` among what it writes, and the GWT one declares `concentration/*`.
- A transport whose flow does not write `face_flow` is refused when the file is read, with the flow solvers that write it.
- `[simulation.results] keep_face_flows = true` under a flow solver that does not write `face_flow` is refused when the file is read, with the flow solvers that write it.
- `[simulation.results] keep_face_flows` keeps the flow between each pair of connected cells under MODFLOW 6 and MODFLOW-NWT, as `face_flow` with `connection_cells`.
- `Project.gc()` and `hmp catalog gc` measure the project and remove the scratch of dead attempts, what the earlier attempts of sealed runs hold beside their `outcome.json`, the products past the cap that the dry run lists, and the field store of kept trials that reached the project more than 90 days ago, all but the best; `--trial-fields-days` sets the age. The mesh of a trial stays for its replay, a session with no single best keeps every trial, and a project whose `project.toml` does not read is collected from its tree with its product store left as it is.
- MODFLOW 6 and MODFLOW-NWT write `face_flow`, one value per connection of two active cells and positive from the smaller flat index to the larger, with `connection_cells`, the two cells of each connection. The diagonal of MODFLOW 6 `FLOW-JA-FACE` is never kept.
- Series names have the shape `time` in the field registry, and a backend declares the series it writes in `writes`. The linear reservoir declares `discharge`, `reservoir_storage` and `budgets`, and writes the unit the registry gives, `m` for the stored depth.
- source = "url" for the data variables read from one file. https, or http with a sha256. The URL only fills the data cache, and the run reads the file.
- `hydromodpy.model.supports` holds the closed set of traits a solver backend lists in `supports`: the boundary kinds,
  the fields of `ModelOptions` and the initial states `head_rule`, `steady_start`, `cyclic_start` and `prior_state`.
- `solver.sink_fill = true`, `solver.drain_band_depth_m` and `solver.drain_conductance_floor_m2_s` away from their
  defaults, and `[flow.sinks_sources.etp]` are refused under Boussinesq, which reads none of them.
- A transport run behind a steady start whose heads did not converge stops with `SolverDivergedError`, where it used
  to start with a warning. The replay of a sealed run still warns.
- MODFLOW 6 can rerun a solved model for a new K or Sy. It copies the input files of the solved run, rewrites only NPF
  and DRN for K, STO for Sy, and the file of the properties, and the result is bit-identical to a new build. A start
  from a steady or cyclic solve, a change that turns XT3D on or off, a change of the drain cells, other binaries or
  another shared forcing folder still rebuild.
- `[solver.boussinesq] exchange_mesh` names a mesh bundle folder that the Boussinesq solver reads as its cells, with
  their conductivity and storage. It is a developer option for the validation cases. A relative path is read from the
  folder of the TOML file.
- The `catchment` mesh engine meshes the catchment as one polygon cell, for a global model. It
  declares the `lumped` capability, and a solver that accepts any planar engine does not read
  it.
- `MeshRequest` carries the catchment outline. The planner fills it for a lumped engine only,
  so the hash of every other request is unchanged.
- The `center_kind` attribute of a mesh can say `interior_point`, the center of the one cell of
  the `catchment` engine, a point inside it from shapely's `point_on_surface`.
- The terrain port accepts the conditioning method `"provided"`, and
  `ConditionedDem.provided(path)` wraps a DEM that another tool conditioned. Both engines route
  it like any conditioned DEM, and `condition_dem` refuses it with `TerrainRequestError`. The
  port does not check that the DEM has no depression.
- `hmp run`, `hmp calibrate`, `hmp spinup`, `hmp export`, `hmp data get` and `hmp campaign array`
  take `--credentials PATH`, `--allow-host HOST` (repeatable) and `--max-download-bytes N`, and
  the command builds the `Environment` of the call out of them.
- The Python verbs `run`, `calibrate`, `spinup` and `export`, and `Project`, `open_project` and
  `Project.launch`, take `environment=`, an `Environment` from `hydromodpy.project.environment`;
  `None` keeps the default, so a run with it does exactly what it did before.
- A `credentials.toml` file outside any project, with one `[[host]]` block per address prefix
  and a password written in clear or read from a file, chosen for a destination by its longest
  matching prefix.
- A source whose declared host is not allowed by the bounds of the call is refused before any
  connection, with the refusal naming the option or argument that widens the list.

- `Model.native_recharge` carries the forcing at the step of its source, in m/s, cut to the window of the run, beside the period view the meshed backends read.
- The field registry holds the station series of `timeseries.parquet` as descriptors of shape `time`: the catchment series, the lake and reach states, and the rates that land in m3 s-1; `VARIABLE_UNITS` is read there no more.
- A solver backend can read the recharge at the step of its source, not only the mean of each period.
- A solver backend whose native step is shorter than a period of the time grid is refused when the document is read.
- The linear_reservoir solver backend, a global model on the one-cell catchment mesh, solved exactly on every piece of constant recharge. It starts from the steady state of its recharge, and a negative recharge is refused.
- A document that writes [flow.param] or [domain.depth_model], or calibrates one of their entries, is refused under a solver backend that reads no aquifer property, such as linear_reservoir.
- A calibration protocol states the observables its stages read. A backend that declares one of them unavailable is reported as unsupported, and a backend that no case of the repository runs is reported as expected to work but untested.
- The export vocabulary lists the simulated series `lak_connection` and `reservoir_storage`, which the time-series registry now holds.
- `hydromodpy.config.check.check(document, partial=True)` checks a whole or a partial configuration section by section and returns every `Diagnostic` at once: the dotted path, a stable code, a severity (`error`, `warning` or `to_fill`) and what the validator said. A required key that is not written yet is `to_fill`. The phrase of each code is in `hydromodpy/schema/phrases.toml`, in English and in French.
- `hmp.check(source, partial=True, inputs=False, environment=None)` checks a project file or a document from Python and returns its list of `Diagnostic`. On a file it gives the line of each key, and once the file has no error and nothing left to fill it adds the findings of the calibration preflight.
- `hmp check --partial` checks a draft, where a missing required key is `to_fill` and refuses nothing. `--inputs` reads the header of each input file, of every case of a `[sites]` project too, and `--lang fr` writes the phrases in French.
- `hmp.check(..., inputs=True)` reads the header of each input file the document names. A local file is opened in a rasterio `Env` of the call. A URL goes through the head-only resolution of `core.io.fetch` under the bounds of the call, then GDAL reads the final URL by `/vsicurl/`, so GDAL never sees the first URL, and a URL without bounds is refused. A DEM must declare a projected CRS in metres, a square pixel and a grid that is not rotated, and the outlet must fall on a valid cell.
- `hmp run` accepts a `.json` request, the serialized form of `RunRequest` (schema `hydromodpy.request.v1`), and takes `--base`, the folder its relative paths are read from. A Docker run is the same command inside the image.
- `hmp.run`, `hmp.calibrate` and `hmp.spinup` take a dict or JSON text with `base=`, through the same loader as a TOML file, and `Project(config, base=)` does the same.
- `hmp.calibrate` and `Project.calibrate` take `force=`. Without it, a calibration that a completed session of its case and of the same solution key answers gives back the report of that session, read from its folder, `extra["identical_to"]` naming it, and nothing runs. `hmp run` on a calibration file does the same and says so, and `hmp run --force` searches again.
- `hmp project new` creates `inputs/` and `configs/` in the project.
- A product store under `.hmp/products/` keeps the meshes and the output of the soil reservoir, keyed by what they read and by the code that computes them. A run, a resume and the trials of a calibration ask it first.
- `[workspace] products_cap_mb` caps the store, 5000 by default. The oldest products go first, never one a running attempt cites.
- A run writes `products.json`, the products it read in order, when its solver step is prepared. A verb called after a run never rewrites it.
- A stored product that cannot be read is discarded and built again. A resume whose cited product is gone builds and stores it under the key of its current inputs.
- `[[data.dem.sources]]` takes `state = "conditioned"` for a DEM another tool filled or breached. HydroModPy skips its own conditioning, still computes the D8 directions and the accumulation, and refuses an aggregation, a crossing notch or a conditioning method beside it.
- A DEM declared conditioned that keeps cells with no lower neighbour gives a warning with their count, and the run store records it.
- The DEM is checked before the terrain chain: a projected CRS in metres, a grid that is not rotated, square pixels within 1 %, a cell size from 1 to 250 m, elevations from -500 to 9000 m, and an outlet on a valid cell.
- `hmp stop REF` and `hmp.stop(ref)` ask a running run or calibration session to stop, by the flag `.hmp/stop.json` of its folder. The run reads it between two steps, between two runs of its plan, and, through libmf6 or Boussinesq, between two time steps. An executable is never killed, so the stop waits for the end of its solve. A stopped run ends `aborted` with `StopRequested`, its process exits with 130, and `hmp run --resume` takes it up from the step it stopped in.
- A calibration session stops when `<session>/.hmp/stop.json` appears, between two batches of trials, and ends aborted with the date of the request as its error. Reopening the session removes the flag.
- `[simulation.time] window_length` cuts a long transient run into windows that end on a stress period end, and `window` picks one or plays them all. Each window is a sealed run named `<name>_w<k>` that starts from the final state of the one before, recorded as its input `initial_state`. A resume names the chain or the window that stopped, with or without the file, and the frozen `config.toml` of a window replays it from that input.
- Every run writes `final_state/`, its last heads, lake stages and SFR reach stages in double precision, sealed with the run. A restart and the next window read it first.
- Every run writes `profile.json`, the time and memory of each step, solve, figure and export, with the age of the process and what was rebuilt from an earlier attempt or read from the project store. A run stopped through its flag keeps the profile of what it did.
- `hmp catalog show` prints a Profile block read from `profile.json` (total time, start-up, solve of each run of the plan, three longest steps, what was reused), and `show_simulation` returns it under the `profile` key. A run of a pre-release says it has no profile and prints the solve time of its seal.
- The README of a sealed run says what a replay costs, read from `profile.json`.
- `hmp replay REF` and `hmp.replay(ref)` play a sealed run or a published copy again and class it: bit when every value hashes the same in double precision, deviation otherwise. `--strict` refuses a deviation.
- The seal of a run gives the digest of the values of every field, every column of a quantity and the final state, taken in double precision before a field is rounded for storage.
- An `[[export]]` block takes `deliver_to`, local or UNC folders or files and `ftp://`, `ftps://` or `sftp://` addresses (sftp through the `sftp` extra, with `host_fingerprint`). Once the run is sealed each file is copied there through `<name>.part`, three attempts each, and every address is checked before the run computes.
- `hmp export <run> --deliver` and `hmp.export(run, deliver=True)` send again what is not delivered, and every file whose bytes changed since.
- A resumed delivery checks each destination against the allowed hosts and folders as the run does, gives a `failed` line for a refused one, and warns of a clear `ftp://` password.
- A file of `exports/` that cannot be read gives a `failed` delivery line without sha256 or bytes, and `hmp export <run> --deliver` exits 1.
- A calibration delivers the promoted run of each case, only once the session is `completed`, and logs a warning when it delivers nothing.
- The refusal of an address no `[[host]]` block answers advises a `prefix` with the port of the address.
- An `sftp://` `key_file` may hold an ed25519, ECDSA or RSA private key.
- `session.json` names, for each phase, the options, the seed, the seed of each restart and the libraries of its optimizer, in an optional `optimizer` block. A `session.json` of a pre-release has none and still reads.
- The trial frame of a session (`Session.trials`) gains `batch`, `rule`, `window`, `solve_s` and `reused`, and `Session.profile()` sums where the search spent its time, by step and by `reused`.
- The method text of a run, `hydromodpy.results.method.method_text`, and its label sentence, `label_text`, in English and in French. The text has five paragraphs: the run, its data with each licence, its calibration, its quality with each check passed, failed or unknown, and its limits. Every sentence is a row of `phrases.toml`.
- A sealed run keeps `mesh/open_water` and `mesh/catchment_cells` beside the mean recharge it already kept. They are the open water and the outline cells the stream criterion read.
- `hydromodpy.results.derive.views.budget_over(run, term, polygon=None, *, crs=None, split=False, name=None)` totals a per-cell budget term over the catchment or any polygon, per time step. With `split=True` it gives the inflow and the outflow, each element counted on its own. A field in m3/s stored per cell outside `budget/`, such as `release_flux`, is summed the same way.
- `TERM_FAMILIES` and `family_terms` of `hydromodpy.core.budget.terms`, so `budget_over(run, "storage")` sums `storage_ss` and `storage_sy` under MODFLOW 6 and reads `storage` under MODFLOW-NWT and Boussinesq.
- `inflow_outflow` of `hydromodpy.core.budget.flux`, the one split of a per-cell budget into inflow and outflow.
- `hmp show SESSION` prints the summary of a calibration session: the trials by status, the best trial, the bounds it reached, why the search stopped and the path of its report. A run goes to `hmp catalog show`.
- `hmp calibrate` writes the report of each session directory it leaves, `sessions/<s>/report/`. `hmp calibrate --no-report` and `hmp.calibrate(..., report=False)` skip it, and a report that fails warns without failing the calibration.
- The seal of a data overview writes `tables.parquet/data_inventory.parquet` and lists the loaded inputs in `inputs.json`. Its stats card, station table and page are drawn from those rows.
- `Run.read`, `Run.table`, `Run.figure` and `Run.show`; `Session` and `RunSet` get `table`, `figure` and `show`. A figure is drawn by the renderer the object was opened with.
- `to_dict` on `StatusReport`, `PlanDraft`, `PublishedProject`, `PublishedLine`, `SpinupResult`, `InstallReport`, `ExampleEntry` and `Comparison`, and two returned types, `CalibrationPlan` and `DoctorReport`.
- `hmp ls --disk` lists runs and sessions from their directories, `hmp ls --plan` says where a `[sites]` plan stands, `hmp show` reads a profile (`--profile`), a cell (`--point`), a ranking (`--rank`), a figure (`--figure`), a report (`--report`) and a sealed table (`--table`), `hmp config figures` lists the figures, and `hmp catalog trash REF` moves a run to the trash.
- `hydromodpy_server`, a thin HTTP layer on the verbs, outside the wheel. It serves one space per organisation, runs each run in its own process, takes a file upload into the project inputs, and needs an authenticating proxy in front. `python -m hydromodpy_server --root ROOT` starts it, and the Docker image carries it.
- A run played inside the HydroModPy image seals the image tag and digest in `provenance.json`, and a replay in another image names the digest change in its lineage. The image installs every extra and the solver binaries at build time, and keeps the versions of its build in `/opt/hmp/constraints.txt`.
- A run refuses a field or a table that its backend does not declare in `writes`, and a simulated series that the series registry does not describe.
- `cutoff_wall_flow`, `groundwater_level`, `groundwater_depth`, `water_level` and `lake_level` have their series descriptor and unit.
- The page of each package lists its modules with the first line of their docstring, generated when the docs are built (directive `hmp-module-table`). A module without a docstring fails the strict build.
- A science map links each theory page to the modules that compute it, their unit tests and the validation cases, read from the pages and the tests when the docs are built (directive `hmp-science-map`). A theory page without a `hmp-tested-by` block, or a prefix in it that is not a module, fails the strict build.
- One how-to page, `plug-into-a-port`, lists every port with what a plugin declares, how it registers and the tests that cover it, read from the registries (directive `hmp-port-table`).
- `python -m tools.docs.check_readmes` computes the permitted READMEs from the layer matrix and the registries, and refuses any other README under `hydromodpy/`, a README that is too long, a bullet with a bold label, a dash used as punctuation, a closing summary or French.
- `python -m tools.docs.check_refs` also checks that a repository path between backticks in a README of a package or on a contributor page exists.
- The README of a run says what the run does not give: a change in time on a steady run, the state inside a stress period otherwise, the flow between cells unless `keep_face_flows` is set, and a residence time without particle tracking. It gives that setting only when the solver of the run writes the flow and the run is not a kept calibration trial.
- The main CI plays the scenarios in parallel, gates the line and branch coverage of each sub-package of `hydromodpy` from one table, `tools/ci/coverage_floors.toml`, checked by `tools/ci/coverage_floors.py`, and on each push proves that the test functions a change removes lose no covered line, branch or killed mutant of their modules. The table replaces the 45 coverage report lines and the four coverage jobs of the main CI.
- `tools/ci/proof.py` with `select`, `prove`, `range` and `week`: it picks the test functions a change removes and the tests that stand for them, then runs `tools/ci/removal_proof.py check` to prove that no line, branch or killed mutant of their modules is lost. A change that also edits `hydromodpy/` is refused. A push is proved commit by commit against each parent, a pull request as one change.
- `python tools/ci/local.py list|run` replays the Linux, Python 3.13 steps of the CI workflows on a local machine. It plays each identical test command once, lists every other step as not played locally with its reason, and writes one log per step and a `status` file.
- Weekly jobs replay the frozen MODFLOW 6 gmsh run with one and four BLAS threads and keep its field-scale gaps and the processor as an artifact, prove the test removals of the week at the package scope, and play every Windows proof, the server path and two runs in two processes on Windows.
- The Docker image is published on each version tag to `ghcr.io/hydromodpy/hydromodpy`, with `latest` only outside pre-releases, and a small run plays and replays at the bit inside each image the CI builds.
- Contributors: `tests/regression/frozen_documents/v2.0.0-pre/` keeps the documents of a pre-release that `frozen_runs` does not hold (publication, install index, plan, lockfile, sidecars, data caches, trial series, the six documents of a sealed job, site catalog), written on a synthetic island by `python -m tools.freeze_documents`, and a test reads each one with the readers of this version.
- A page for users of version 1, with the table of old keys and commands.
- A `NOTICE` file with the licences of PyHELP and of the data, and `version` in `CITATION.cff`.
- `hydromodpy_version_min` in `workspace.toml` is enforced.
- A sha256 for each file of a run. `hmp doctor` reports a sealed file that is missing or changed.
- `--format table|json|csv` on the commands that print a result, and a `HMPY.Exxx` code at the start of each error line.
- JSON Schemas for `manifest.json`, `provenance.json` and the output of `hmp calibrate`.
- A transient Boussinesq run writes a `storage` budget term, so its domain budget closes.
- `[calibration] validation_window = {start, end}` keeps dates apart from the search. Each trial is also scored on them, under `validation.cost`. The promoted run stores the period and the score in `checks.calibrated_by`.
- `[metrics] window` minus the validation window is the default calibration window. A validation window that overlaps it, leaves a bound open or has no dated record is refused by name.
- `Project.calibrate()` takes `protocol`, `case`, `resume`, `dry_run`, `workspace`, `project`, `project_label`, `metric_fn` and `objective` by name on every route. `dry_run=True` returns the plan.
- `flow.sinks_sources.recharge.factor` multiplies the recharge in force. The default of 1 changes nothing. A calibration reaches it as `recharge.factor`, searched in log space between 0.5 and 2.
- `vka` can be calibrated under MODFLOW 6 as `[calibration.parameters.vka]`, in log space. It is not offered when the project declares `Kv`.
- `hmp campaign promote CASE` without `--trial` lists the five best completed trials. `hmp config targets` shows the search space, the draw and the default bounds of each target.
- `hmp check` refuses `normal` sampling on `lhs` and `optuna`, and a calibrated recharge factor when the run has no recharge to multiply.
- `docs/source/reference/outputs.md` lists every field array and every station series a run stores, with its path, unit and dimensions, read from `hydromodpy/results/field_registry.py`.
- In the docs, the `{default}` role writes the default of a TOML key from the registry, and `python -m tools.docs.check_page` refuses a cited path of the repository that does not exist.
- The report of a run draws 15 figures and the report of a session 4, with new file stems (`network_agreement`, `generated_network`, `flowing_frequency`, `water_budget`, `hydrograph_log`, `watertable_elevation`, `calibration_landscape`, `scatter_one_to_one`, `lake_stage` and the others `report.json` lists). Three pairs of former figures are merged. A figure the run cannot feed, such as `generated_network` on a run with no generated network, is not drawn and the log says why. `lake_stage` of a best run takes its lake from the run, and is skipped with the reason when the run holds more than one.
- `hmp config figures` lists what can be drawn, one row per name with its kind, frame, label, unit and status. `--kind frame|preset|special|variable` keeps one kind and `--run RUN` says what that run can draw. The JSON schema is `hmp.config.figures.v3`.
- A preset written in the `[display.presets]` of a project file is found by name on a run that already exists, so `hmp show RUN --figure NAME` draws it without a new run.
- The overview, cohort and comparison images take the new look (the `[display] theme`, 300 dpi, absolute kilometre ticks on the overview maps). The observed network is drawn in a light blue over a relief, where the dark blue was lost in the valleys.
- `quicklook` refuses a per-cell field and names the call that draws it, `run.figure(name)`.
- A flow parameter (K, Sy, Ss and the others of `[flow.param]`) can be read from a GeoTIFF that holds its own value in each pixel. Declare the raster by name under `[[data.property_map.sources]]` (`name`, `path`) and write `kind = "raster"` and `map = "<name>"` in `[flow.param.<id>.field]`, with the `unit` of the pixels. Each cell takes the mean of the pixels it covers, whatever its shape (regular, triangle or Voronoi), geometric for a conductivity and arithmetic for the others unless `mean` names `arithmetic`, `geometric` or `harmonic`. A map in another CRS than the mesh is read where it lies, without resampling. An active cell the map does not cover is refused with the name of the map, and a calibration of a parameter read from a map is refused before the first run.
- `base_config` takes a list of files, such as `base_config = ["sites/nancon.toml", "experiments/steady.toml"]`, and each of them may inherit others. A file two bases inherit is read once. For each key the most derived file that writes it wins, and two files that do not inherit each other must agree, or the file is refused with both names and both values. The items they add with `__append` are all kept, bases first. `hmp config resolve FILE --origin` writes each value of the merged file with the file that set it.

### Changed
- A TOML key renamed after 2.0.0 keeps loading, with a warning, until 3.0, so a file written for 2.0.0 loads in every 2.x. Inside the 2 line a stable key moves and is never removed, and `changes.toml` refuses a row that would remove one. A key that only a pre-release wrote keeps its delay and is refused from 2.2.0. Old Python names and old `hmp` commands keep the rule of two minor versions.
- An overlay that inherits a file the run file also inherits no longer applies that file again over the run file. The file is read once, and the values of the run file hold.
- The banner of a calibration protocol names its departures from the paper on one line, with the value of each, and `-v` says how each one departs. It took about forty lines.
- A transient run whose `[flow.param]` declares no `Sy` or no `Ss` takes `Sy = 0.05` and `Ss = 1e-5 1/m` as homogeneous fields, with a warning that names them, where MODFLOW refused it. Declare `[flow.param.Sy.field]` and `[flow.param.Ss.field]` to set other values.
- A NetCDF export opens in QGIS as a mesh with its CRS and every field. A model of one layer writes its fields without a `layer` dimension, so `ds["head"]` is `(time, n_face)` there. The `crs` variable carries `epsg` and `wkt` for MDAL, and `idomain` is a 32-bit integer, since MDAL dropped the whole mesh on a byte. QGIS also lists the file as rasters one row high: open the mesh. `layer` of `[[export]]` is a user key.
- `hmp.run` with `until_step`, played again with the same request, gives back the sealed run with the same solution key, or the partial run that already reached that step, instead of opening a new version. The check reads the run and claims nothing, and `outcome.json` now records the solution key for it.
- The seal names the attempt that wrote it, as `outcome.json` does, also when `prepare_solver` ran in an earlier attempt or window.
- A run stopped at `prepare_solver` now stores the ground of every cell (`mesh/topography`) when the flow backend builds a cell column, so its grid draws on the relief before the solve. The extractor writes it again after the solve, so a lake bed carved by MODFLOW 6 is the ground the run keeps. The stored bytes of a completed run do not change.
- The top and the bottom of every cell are built once at `prepare_solver`, on `Model.geometry.column`, and the MODFLOW 6, MODFLOW-NWT and Boussinesq builds read them instead of sampling the DEM again. The stored topography and heads are byte-identical. `TopSamplingConfig` moves to `hydromodpy.model.domain.top_sampling_config`, and a flow backend declares `cell_column`, `None` when it reads none.
- `hmp.open`, `RunOutcome.open()` and `Project.simulate(until_step=...)` give a partial `Run` for a run that wrote its facts but is not sealed yet. It reads and draws, and `record`, `checks`, `inputs` and `label()` still refuse until the seal. A run directory that wrote no facts is still refused.
- Figures have a new default look. A map carries its variable and unit as a left title and the time drawn as a right title, where a whole month reads `January 2017`. Its frame is bare with a scale bar in place of the km coordinates, the relief shades it, and the network and the catchment outline are drawn by default. A figure of one map takes the height of its map. Elevations use hypsometric tints, water levels blues to greens, and a water-table depth reads blue where the water is shallow. A mask leaves its class 0 undrawn, and `reduce = "frequency"` leaves the cells at zero undrawn. A section of a water table draws its lines through the cell centres, the ground in brown and the water in blue. It is cut under the water table when the aquifer is more than twice thicker than the ground above it, and a note gives the elevation of the base. `bbox` sets the window of a section, distances then elevations. The legend of a map or of a section sits inside the axes.
- A map keeps its relief and its scale bar when a figure writes its own `overlays`. The list replaces the outline, the network and the outlet only, so `overlays = ["mesh", "outline"]` no longer drops the shading and the scale, and `overlays = []` draws the map with these two alone.
- The example projects ask their figures with `[[display.figure]]`. A figure with `when = "session"` in a run file is not drawn by `hmp run`. Three example figures changed in kind: the concentration boxplot of example 09 reads in kg/m³ without its 50 mg/L line, and the water table depth maps of examples 00 and 06 no longer overlay the seepage cells or the particles, which `overlays = ["seepage", "pathlines"]` draws. Six example scripts still call a former figure name and are refused with the request to write: `run_manual.py` of examples 00, 01, 02, 03 and 05, and `build_concentration_animation.py` of example 09.
- The frozen runs of `tests/regression/frozen_runs` and `tests/regression/frozen_replay` are written again by their tools. Their values are those of 2.0.0rc1, except `mass_balance.percent_error` and `budget_pct`, which follow the change `mass_balance_percent_error_rounded`.
- The register of changes is `hydromodpy/schema/changes.toml`, read by `hydromodpy/schema/changes.py`. It lists each bug fix and each rule that moves a number, each default that moves with an edition, and each key that moves. The migration of a configuration is its rows of `document = "config"`, the label of a run reads its bugs, and the `Numbers` section of this changelog is generated from it. `hydromodpy/results/known_issues.toml` is removed.
- The maps of `hmp diff` and of the run comparison show a variable in its display unit, so a recharge reads in mm/day where the old maps used the stored unit.
- `[[simulation.process]] type`, which `hmp init` of a pre-release wrote, loads with a warning under its name `kind` and is refused from 2.2.0.
- `hmp run --frozen` no longer counts as a difference a key that the sealed `config.resolved.toml` does not write, when the replay holds it at its default. `lineage.drift` of a rerun lists such keys under `new_at_default`.
- A known bug of a data source declasses only the runs whose `config.toml` declares that source, through the token `source@<section>_<source>`. The three Hub'Eau bugs of a pre-release name `source@hydrometry_hubeau`, so a run that declares no Hub'Eau hydrometry keeps its label.
- `label_of` and `labelled_identity` of `hydromodpy.results.record.label` take the folder of the run, whose `config.toml` says the sources the run declared.
- The refusals of calibration keys, `flow.param` ids, `[export]` tables, `[flow.bc.<family>.<id>]` tables and sgrid keys of a pre-release of 2.0 name every key with its current name and say that this version does not rewrite the file. `renamed_to` of `hydromodpy.calibration.config_terms` takes the old key first.
- The refusal of a key only a pre-release wrote carries one fault per key in `details`, each with its JSON pointer, and the file in `source`.
- The sidecar reader applies the rows of `schema/changes.toml` marked `document = "sidecar"` instead of renaming `custom` to `file` in code.
- A transport backend receives the frozen `Model` of its flow, its options, the run slot of its flow and the `SolverRun` of that flow, through `build(model, options, slot, upstream=())`. It no longer reads the setup, the configuration or the run store.
- MODFLOW-NWT writes its flow-transport link file when a later run of the plan reads `face_flow`, and no longer looks for a run named `mt3dms` in the plan.
- The concentration of a transport run is stored under `concentration/<species>`, named by `spc_name`. Runs written by a pre-release still read.
- The calibration catalog lists the calibrable options of the backend that runs. `vka` is found that way.
- Every data source that goes to the network now does it under the bounds of the call, with its allowed hosts, byte ceiling and timeout: OpenStreetMap, EU-Hydro, BD Topage, SHOM, the two crossings sources, Hub'Eau piezometry, water quality and intermittency, and the area check of the gauge. Before, each opened a client under the default bounds.
- `hydromodpy.data.sites.importers.rows_from_hubeau` takes `bounds`, the bounds of the call for the station search and the BD Topage snap.
- The setup step resolves every [data] file and url source under the bounds of the call before the run is named, so allowed_roots holds for every section and not only for the DEM.
- Lake geometry, abacus and bathymetry are read by their data readers and bound by lake id again, and a cutoff wall or flow barrier line_path is read from the project root.
- GeographicConfig.from_outlet, from_dem and from_polygon lose their ignored dem argument.

- Every download goes through hydromodpy.core.io.fetch, with a client made for each call and the bounds of the call: allowed hosts, a byte cap of 2 GiB by default, and no private address unless the host is allowed by name. Redirections are followed by hand and checked at each hop.
- source = "custom" is now source = "file" in every [[data.<variable>.sources]]. hmp doctor --fix-config rewrites it, and a sealed run reads it.
- A relative path is read from the project root only. A bare file name is no longer looked up in the workspace data folder, and a path that starts with a URL scheme is refused.
- The refusal of a bare file name gives the workspace name to write, `workspace:<name>`, when the file is in the folder of its variable.
- `[[mesh.refinement_zone]] path` is read as every other input file. A relative path is read from the project root, `workspace:<name>` reads `data/refinement_zone/<name>`, and a bare name is refused with the form to write. It was looked up in `data/refinement_zone/`, then in the data folder, then beside the configuration. A run tracks the layer with its digest and freezes it in that form.
- `hmp publish --package` reads a station folder whose files are named `<variable>_file_<id>_...`, as a run does, and no longer looks a file it does not find up in `data/<variable>/`.
- The lake and wall files are read by hydromodpy.data, and the binders of hydromodpy.model receive geometries and tables.
- `hydromodpy.analysis.compare` is now `hydromodpy.project.compare`, and `hydromodpy.examples` is now
  `hydromodpy.project.examples`. The rows behind `hmp example list` and `show` are `hydromodpy.project.examples.rows`.
- `masstransfer` of MODFLOW-NWT moved to `hydromodpy.solver.modflow_nwt.mt3dms.masstransfer`.
- `hydromodpy.solver.modflow_nwt.modpath._resolvers` is now the public module
  `hydromodpy.solver.modflow_nwt.modpath.resolvers`.
- The code behind `hmp catalog`, `data`, `lock`, `privacy`, `project`, `viz` and `workspace` moved from
  `hydromodpy.cli._workers` into the package each verb serves (`results.catalog.listing`, `results.catalog.liveness`,
  `results.catalog.privacy`, `results.catalog.indexer`, `results.catalog.federation`, `data.request.cache_verbs`,
  `data.workspace.folders`, `project.lock`, `display.catalog_figures`). The old paths are gone. Every command prints
  and exits as before.
- `find_workspace`, `find_data_workspace` and `find_workspace_root` moved from `hydromodpy.cli.helpers` to
  `hydromodpy.core.workspace.resolve`. `path_size` moved to `hydromodpy.core.io.filesystem`, `project_root_at` and
  `sites_project_root` to `hydromodpy.core.state.result_dirs`, and `remove_for_good` to `hydromodpy.results.trash`.
- `hmp run script.py` now says to run the script with `python`.
- `hmp dev test`, `hmp dev run-script` and `hmp dev examples` left the wheel. In a source checkout, run
  `python -m tools.dev test`, `python -m tools.dev run-script` or `python -m tools.dev examples manifest`. `hmp dev`
  answers with the new form.
- `hydromodpy.model` is new. It holds what a solver receives: `domain` (from `spatial.domain` and `spatial.lake_bed`,
  whose modules are now `model.domain.lake_bed_abacus` and `lake_bed_regrid`), `properties` (from `spatial.field`, with
  `physics.flow.physical_properties` and `property_ids`, and `solver.base.properties` now
  `model.properties.property_table`), `forcing` (from `spatial.forcing` and `physics.forcing`, with `physics.base.forcing`
  now `model.forcing.dated_forcing`, `physics.flow.time_forcing` now `model.forcing.time_forcing` and
  `physics.hydrology.synthetic.forcing` now `model.forcing.synthetic`), `boundaries` (the boundary conditions and the
  binders of `physics.flow`, with `binders.payloads` now `model.boundaries.binder_payloads`), `sinks_sources`, `initial`
  (`physics.flow.initial_conditions` as `initial.config`, `solver.base.initial_conditions` as `initial.heads`, and
  `simulation.spinup_config`), `time` (`regime`, `history_contract`), `soil` (`physics.hydrology.soil_reservoir` and
  `simulation.soil`) and `transport`.
- `Flow` is now in `hydromodpy.model.flow`. `FlowConfig` and its TOML loader are one module,
  `hydromodpy.model.flow_config`, which also holds `from_toml_section`, `normalize_bc_payloads` and
  `resolve_forcing_paths`. `physics.contracts`, `physics.base.payloads`, `physics.base.process_spatial`,
  `physics.flow.runtime_config` and `physics.flow.toml_examples` are modules at the top of `hydromodpy.model`.
- `hydromodpy.physics` and `hydromodpy.simulation` are gone, with every name their package files exported. Import a name
  from the module that defines it. `hmp.physics` and `hmp.simulation` no longer open a package.
- The plan, the planner, the plan runner and the `[simulation]` models moved from `hydromodpy.simulation` to
  `hydromodpy.solver.base`: `plan`, `planner`, `runner`, `transport_runs`, `simulation_config` (was `planning.config`),
  `observation_config` and `results_config`.
- `simulation.post_run` is now `hydromodpy.workflow.steps.run_outputs`, `simulation.catchment_aggregation` is
  `hydromodpy.results.derive.catchment_aggregation`, and `simulation.observation_ingest` is
  `hydromodpy.data.ingest.observations`.
- `spatial.geographic.structure_binders` is now `hydromodpy.model.domain.structure_binders`. `hydromodpy.spatial` no
  longer exports `Domain`, `DomainConfig` and `FieldParam`.
- The schema exported for a bare model class is named after its new module, for example
  `urn:hmp:schema:model.properties.physical_properties.FlowPhysicalProperties`.
- The config schema digest that a lockfile records changes once, because two descriptions name a module that moved.
  `hmp lock verify` reports it and still passes.
- `hydromodpy.mesh` is new. It holds what `hydromodpy.spatial.mesh` held: the mesh request and the `[mesh]` config, the
  planner, the engines, the cells and the exchange formats. Import `hydromodpy.spatial.mesh.<module>` as
  `hydromodpy.mesh.<module>`. `planning`, `engines`, `cells`, `io` and the modules at the top keep their names.
- The mesh objects moved from `hydromodpy.spatial.mesh.model` to `hydromodpy.mesh.planar` (`HydroMesh`,
  `PlanarCellMesh`, `CellType`, the geometry, the quality report and the regular grid), so the folder no longer reads
  like `hydromodpy.model`.
- `watershed_cell_mask` moved from `hydromodpy.spatial.geographic.delineated_catchment` to
  `hydromodpy.mesh.cells.in_polygons`, next to the cell mask it calls.
- `hydromodpy.spatial` no longer exports `CellBlock`, `CellType` and `HydroMesh`. Import them from
  `hydromodpy.mesh.planar.hydro_mesh` and `hydromodpy.mesh.planar.cell_types`.
- The entry-point group of mesh engines is still `hydromodpy.mesh.engine`.
- `hydromodpy.catchment` is new. It holds what was left of `hydromodpy.spatial` once `model` and `mesh` had their own
  package: `terrain`, `delineation`, `drainage` and `administrative`, unchanged inside, and the geographic pipeline in
  three parts. `algorithms` was `spatial.geographic.core`, and also holds `dem_metadata`, `geographic_paths` and
  `river_network_config`. `synthetic` was `spatial.geographic.synthetic`, with `synthetic_config`. `preprocess` is the
  rest of `spatial.geographic` (configuration, cache, pipeline, store ingestion, subbasin, regional flow job), with
  `pipeline_steps`. So `hydromodpy.spatial.geographic.core.pipeline_steps` is now
  `hydromodpy.catchment.preprocess.pipeline_steps`, and `hydromodpy.spatial.geographic.synthetic_config` is now
  `hydromodpy.catchment.synthetic.synthetic_config`.
- `RasterSupport`, `Surface`, `PreparedSurfaceSampler` and the geology source protocol are now in
  `hydromodpy.catchment.raster_support`, `surface`, `surface_sampling` and `protocols`. `spatial.job_inputs` is now
  `hydromodpy.model.domain.job_inputs`, next to the `domain-build` worker.
- `hydromodpy.spatial` is gone, with every name its package file exported. Import a name from the module that defines
  it. `hmp.spatial` no longer opens a package.
- `hydromodpy.catchment.terrain` no longer re-exports the terrain port. Import `TerrainEngine`, `CappedBreach` and the
  other port names from `hydromodpy.catchment.terrain.port`, and the two engines from `numpy_engine` and
  `whitebox_engine`. The entry-point group of terrain engines is still `hydromodpy.terrain.engine`.
- The bundled `departement.gpkg` moved with `administrative` to `hydromodpy/catchment/administrative/`.
- The solver backends read a frozen `hydromodpy.model.model.Model`: the geometry, the properties as profiles, the
  boundaries, the recharge, the ETP, the wells, the lakes, the SFR networks, the barriers, the start state, the time and
  four `[solver]` options. The `prepare_solver` step builds it once per run with `model_from_flow` and puts it on
  `setup.model`. `Modflow6`, `ModflowNwt` and `Boussinesq` keep it in `inputs` and never change it.
- `Modflow6` and `ModflowNwt` no longer take the geographic object, and their `pre_processing(model, options)` takes the
  `Model` in place of the flow, the domain and the cell mesh. `Boussinesq(model=..., runtime=...)` reads the `Model`
  and the `[flow.runtime]` options.
- `Flow` loses the fifteen Boussinesq settings it copied from `[flow.runtime]` (`runtime_backend`,
  `surface_interaction_model`, `partition_release_depth_m`, `runtime_max_iterations`, `runtime_tol_residual_inf`,
  `runtime_tol_state_update_inf`, `vi_substeps_per_period`, `vi_substep_on_failure`, `vi_max_adaptive_substeps`,
  `ts_vi_steps_per_period`, `ts_vi_adapt`, `ts_vi_dt_min_fraction`, `ts_vi_dt_max_fraction`, `ts_vi_type`,
  `ts_vi_snes_type`) and the unread `initial_condition_types` and `boundary_condition_application_domains`. Boussinesq
  reads `[flow.runtime]`.
- The start of a run is one of five records of `hydromodpy.model.initial.state`: `HeadRule`, `SteadyStart`,
  `CyclicStart`, `PriorState` and `SolvedState`. The models of the steady start and of a spin-up cycle are
  `steady_variant` and `cycle_variant` of `hydromodpy.model.model`, which return a new model. They replace
  `steady_flow_copy_for_initialization`, `cyclic_flow_copy_for_initialization`,
  `flow_uses_steady_state_initial_condition`, `flow_uses_cyclic_spinup` and `resolve_head_initial_condition`.
- `hydromodpy.model.initial.config` and `spinup_config` are one module, `hydromodpy.model.initial_config`. It also holds
  the `[flow.ic]` strategy readers (`initial_state_of`, `steady_state_strategy_of`, `cyclic_spinup_strategy_of`), which
  leave `hydromodpy.model.initial.heads`. `heads.py` keeps the numpy kernels and gains `restart_start_heads`.
- The soil reservoir modules other than the kernel move to `hydromodpy.model.forcing`: `soil.config`, `soil.columns`,
  `soil.grids`, `soil.recharge` and `soil.budget` are now `forcing.soil_config`, `soil_columns`, `soil_grids`,
  `soil_forcing` and `soil_budget`. `hydromodpy.model.soil` keeps `kernel`.
- The earlier run that `flow.restart_from` names is read once, before the solve, by
  `hydromodpy.results.storage.prior_state`. A run solved on another mesh is refused there with the same message as
  before, and the lake stages of the restart come from the `PriorState` of the model. `verify_restart_mesh`,
  `read_restart_lake_stages` and `read_final_head` move there from
  `hydromodpy.solver.modflow6.builders.initial_conditions`, with `written_step` and `reoriented_rows` from
  `hydromodpy.solver.modflow6.support.written_grid`, which is gone.
- `map_flow_properties`, `resolve_flow_property_arrays`, `require_positive_conductivity` and `require_positive_storage`
  take `profiles=` instead of `flow=`. A per-cell property override is set with `Model.with_properties`, which refuses a
  name that sets no property, and a `properties` key in the per-run overrides of the run context is refused by name.
- `ensure_flow` moves from `hydromodpy.solver.base.runner` to `hydromodpy.workflow.steps.data`. The runner no longer
  builds a `Flow`, and a flow run without the `Model` of the `prepare_solver` step stops with a `ConfigError` that names
  the step.
- `build_preprocess_options`, `require_cell_mesh` and `run_flow_model` read `setup.model` instead of `setup.flow`,
  `setup.domain`, `setup.cell_mesh` and `cfg.solver`. `channel_exits_for_build` takes the `ChannelRasters` that
  `channel_rasters_for_run` chooses, `run_basin` and the catchment functions take a `CatchmentGeometry`,
  `networks_route_drainage` takes a `Model`, `resolve_first_period_steady` takes `model=` and `step_persist_params` takes
  the parameter profiles of the `Model` instead of a `Flow`.
- The MODPATH and MT3DMS models read the DEM grid and the catchment polygon from `Model.geometry` through the MODFLOW-NWT
  solver. `get_geographic` of `hydromodpy.solver.modflow_nwt.modpath.resolvers` is replaced by `get_raster` and
  `get_catchment`.
- The auxiliary steady solve of MODFLOW 6 and MODFLOW-NWT always starts from the top of the model. It started 0.01 m
  below the top when `[flow.runtime]` set `backend = "petsc"` and `surface_interaction_model = "vi_obstacle"`, two
  Boussinesq settings. See the recipe `modflow_steady_start_ignores_boussinesq_runtime` of `changes.toml`.
- Every plugin surface (solver backends and extractors, data sources, mesh and terrain engines, trial evaluators)
  resolves through one registry class, `hydromodpy.core.plugin_registry.PluginRegistry`, with the calls
  `register`, `get` and `names`. A registry keys a class on one or more of its attributes joined by `_`, and an
  entry-point name is compared with that join and never split. The entry-point groups keep their names.
- Each registry module exposes its registry object and no module function: `solvers` and `extractors` in
  `hydromodpy.solver.base.registry`, `data_sources` in `hydromodpy.data.source.registry`, `mesh_engines` in
  `hydromodpy.mesh.registry`, `terrain_engines` in `hydromodpy.catchment.terrain.registry` and `evaluators` in
  `hydromodpy.calibration.evaluation.registry`. Write `mesh_engines.get(name)`, `terrain_engines.create(name)` or
  `evaluators.register(cls)` where the module functions `get`, `create`, `register`, `unregister` and `load_plugins`
  were called, `mesh_engines.names()` for `list_*_ids()`,
  `mesh_engines.names(shipped_only=True)` for `builtin_*_ids()`, `name in mesh_engines.names()` for
  `is_registered(name)`, and `evaluators.get(name).evaluator_id` for `resolve_id(name)`.
- A solver backend declares on its adapter class `name`, `process_type`, `accepted_meshes`, `geometry`, `writes`,
  `reads`, `supports`, `options`, `category`, `native_step`, `mutable` and `requires`. `solver_name` becomes `name`,
  `capabilities` is split into `writes` and `supports`, and the category moves from the extractor to the adapter. The
  registry refuses a backend that lacks one of them or declares one with the wrong type, and names it.
- An unknown solver key raises `SolverInputError` instead of `KeyError`.
- The category a run records in its manifest is the one its solver backend declares. The shipped backends keep theirs,
  and a third-party backend records its own where it recorded none.
- The refusals of `flow.restart_from` and of a cyclic spin-up read the traits `prior_state` and `cyclic_start` in the
  `supports` of the backend, and their message names the trait.
- `primary_solver_for_simulation` of `hydromodpy.workflow.steps.prepare_solver.facts` is now
  `primary_run_for_simulation` and returns the process type with the solver.
- The solver catalog of the reference shows what each backend declares (category, grid, meshes, what it writes and the
  traits it supports) in place of the capability names.
- `solver.backend` is a string, the name of a registered flow solver, for example `solver.backend = "modflow6"`. The
  table form `[solver.backend] kind = "..."`, and `kind = "custom"` with `name`, still loads with a warning, and
  `hmp doctor --fix-config` rewrites it. An unknown name is refused with the names this installation serves. A run under a
  plugin solver no longer lists `solver.backend` among its experimental keys.
- The settings of a flow solver are written under `[solver.<name>]`: `[modflow6]` is now `[solver.modflow6]`,
  `[modflownwt]` is now `[solver.modflow_nwt]` and `[flow.runtime]` is now `[solver.boussinesq]`. The old tables load
  with a warning, and `hmp doctor --fix-config` moves them. A plugin solver gets its own table, checked by its options
  class. A run sealed with the old tables reads back in silence, and `hmp run --frozen` compares them where they are
  now.
- `config.resolved.toml` holds the settings table of the flow solver the run used and the tables the file wrote, not
  the table of every shipped solver. A table of a solver that did not run counts for no drift on a replay.
- A name in `[[simulation.process]] solvers` is refused when the file is read if no solver of that process serves it,
  with the names this installation serves.
- A key the chosen flow solver does not honor is refused when the file is read, from the supports the solver declares,
  and the refusal names the solvers that honor it. A sealed run still reads and only warns. The K tensor, the
  pass-through cells of `[domain.layers]` and a layering under Boussinesq are now refused with
  `IncompatibleCapabilitiesError`, like a boundary, a restart or a soil reservoir the solver does not read.
- A transport solver is refused when the file is read if its `requires` does not name the flow solver of the run, with
  the flows it follows. A MODFLOW 6 flow with MODPATH or MT3DMS used to be refused only when the plan was built.
- An unknown key of `[flow.bc]` is refused with the seven boundaries the table holds, `drainage` included.
- The metric names a file may write come from one table, `hydromodpy.core.scoring.metric_table.METRIC_SPECS`. The
  names accepted do not change. `METRIC_SENSE` and `MetricSense` moved there from
  `hydromodpy.results.catalog.constants`, `METRIC_NAMES` of `hydromodpy.results.metric_rule` became `RUN_METRIC_NAMES`
  there, and `LOG_METRICS`, `DIMENSIONLESS` and `CLIPPED_METRICS` became flags of the table rows.
- `calibration.evaluator`, `calibration.forward_model`, `mesh.engine` and `geographic.terrain_engine` are refused with
  one sentence that names the key, the value and the names this installation serves.
- A solver backend is called through `validate`, `build`, `run`, `extract` and `cleanup`. It receives a frozen `Model`,
  its options and a `RunSlot` that names its folder, its run name, its solver binaries, whether to stop before the
  solve, and the folder of the forcing files a calibration trial shares. `execute` is gone, and `RunExecutionResult` is
  now `SolverRun`, with `primary_model` renamed `solver_model` and `solver_output_dir` renamed `output_dir`.
- `extract` receives a `Retention` of `hydromodpy.results.storage.kept`, built from `keep_per_cell_budget` and
  `keep_solver_files`, instead of keywords read from its signature. The extractor port `OutputAdapter` moved to
  `hydromodpy.solver.base.adapter_protocol`, and an extractor answers `extract(solver_run, store, retention)`. The
  dry-cell sentinels of MODFLOW-NWT come from its own options, and the start date and the vertical layout from the
  `Model` of the run.
- `extract_observables(ctx, store, requests)` of a flow adapter is now `observables(solver_run, requests)`,
  `locate_cell` and `top_active_layer` take the `SolverRun`, and `declared_observables` receives the ids of the active
  conditions of `[flow]` instead of the configuration.
- The runner of a plan records one `SolverRun` per run in `execution.solver_runs`, which replaces `models_by_run_id` and
  `output_dirs_by_run_id`. A consumer reads the product of its run as `RunContext.solver_run`, and a transport run reads
  its flow run as `RunContext.upstream`.
- A calibration trial asks for its run name, its stop before the solve and its forcing folder through a typed
  `SlotRequest` on the setup, which replaces `setup.flow_runtime_overrides`. The solver no longer recognises a trial by
  the name of its folder. `TrialSandbox.flow_overrides` is now `TrialSandbox.slot_request()`.
- The flow adapters moved to `solver/<backend>/adapter.py` for `modflow6`, `modflow_nwt` and `boussinesq`, and
  `solver/boussinesq/adapters/` is gone. The transport adapters stay in `adapters/`.
- The Boussinesq settings class `FlowRuntimeConfig` of `hydromodpy.model.runtime_config` is now `BoussinesqOptions` of
  `hydromodpy.solver.boussinesq.options`, the table `[solver.boussinesq]`. `FLOW_RUNTIME_KEYS` now lives in
  `hydromodpy.model.flow_config`.
- The Boussinesq scratch folder is named after the run like the other backends, so parallel calibration trials each get
  their own folder. Its extractor writes the diagnostics of the variational inequality solve into the diagnostics folder
  of the run store when it extracts.
- The auxiliary steady solve and the spin-up cycles of MODFLOW 6 solve in a slot derived from the run, with its binaries
  and its shared forcing folder.
- A resumed run puts back one `SolverRun` per solver folder it recorded, and a missing solver output folder raises
  `NothingThereError`. A per-cell budget that `keep_per_cell_budget = false` leaves out raises `ConfigError`.
- `hmp catalog rerun` calls `hydromodpy.project.dispatch.rerun.rerun_config` directly.
- `engine_accepted` moves from `hydromodpy.mesh.port` to `hydromodpy.mesh.registry` and
  resolves the engine itself.
- The terrain port is shorter. `require_batch`, `require_rank_preserving`,
  `require_snap_method` and `require_untransformed` are folded into `require_delineable` and
  `require_stream`, and the refusals of an engine are `require_conditioning`,
  `require_accumulation`, `require_stream` and `require_delineable`. A refusal keeps its
  exception class, and some messages are shorter. `terrain.port` has no `__all__`.
- `get_whitebox_backend`, `clear_whitebox_backend_cache`, `resolve_delineation_backend` and
  `backend_has_callables` are defined in `hydromodpy.catchment.delineation`. The classes
  `WhiteboxWorkflowsBackend`, `WhiteboxRasterBackend`, `WhiteboxFlowBackend` and
  `WhiteboxDelineationBackend` are no longer attributes of that package. Import them from
  `hydromodpy.catchment.delineation.whitebox_workflows_backend`.
- The channel tree and the per-cell discharge routing move from
  `hydromodpy.solver.modflow_common` to `hydromodpy.catchment.drainage.channel_tree` and
  `hydromodpy.catchment.drainage.routing`. `project_channel_tree` is split in two:
  `channel_exits` reads the cell numbers of the pixels of A, and `pin_channel` reads the active
  columns and the lakes of a backend. `upstream_area` takes the cell areas and returns the
  areas with the largest drainable share, in place of `upstream_area_m2`.
  `channel_rasters_for_run` moves to `hydromodpy.model.domain.geometry`.
  `routing_graph_for_model` and `flat_cell_index` move to
  `hydromodpy.solver.modflow_common.observable_extraction`.
- `Model.geometry.channel_exits` carries the river network A read on the mesh cells.
  `prepare_solver` reads it once, when the river network step ran or an SFR network was
  delineated from A and the three rasters exist.
- `build_solver_mesh_descent` takes `channel_exits` in place of `channel_tree`.
  `channel_exits_for_build` of `hydromodpy.solver.modflow_common.flow_directions` replaces
  `channel_tree_for_run`: it keeps the rule of a build (A off, no folder, rasters missing, or
  an SFR network that needs A) and returns the exits of the `Model`, and a `Model` that did not
  read an A the build needs is refused.
- Every data source is a class of the DataSource port, registered under its section and its name,
  for example `data_sources.get("hydrometry", "hubeau")`. Hub'Eau, SIM2, Explore2, IGN, BRGM, SHOM,
  BD TOPO, ROE and the two computed sources join the three river networks, and the `SOURCES`
  tables of the variable managers are gone.
- A result of the files kind carries `FileRecord` entries (path, sha256, state, nodata, origin)
  instead of bare paths, and a source that declares no selector accepts a request with neither an
  extent nor stations.
- `hosts` is read on the source instance, and a shipped source reads its hosts from
  `hydromodpy.schema.sources` instead of writing its own copy.
- The entry-point name of a plugin data source is `<section>_<source_id>`, as for solver
  backends, and the installed member of a data request resolves its name among the plugin
  source ids, refusing an ambiguity by naming the keys.
- Hydrometry, piezometry, water quality and intermittency download the same observations as
  before through the four Hub'Eau source classes, and `[site] gauge` takes its station sources
  from the `station_ids` selector a source declares instead of a fixed list of names.
- Meteorological and hydrogeological grids (SIM2, Explore2) and computed sources
  (SyntheticRecharge, ConstantSeaLevel, ShomSeaLevel) conform to the DataSource port and are
  registered under the common plugin registry.
- The IGN DEM source reads the nodata of the raster header into the `FileRecord` it returns, and
  the crossings sources write their own downloaded GeoPackage under the request directory, page
  by page.
- A geology fetch without any extent is refused by name, where `brgm_1m` used to serve the whole
  national map. The national file stays reachable through `fetch_brgm_1m`.
- Every export format is a class of the export port, registered in
  `hydromodpy.results.exporters.registry.export_formats`. `[[export]].format` and
  `hmp export --as` take a registered name and refuse an unknown one with the list.
- A `[display]` section is checked without importing a module that draws.
- A files fetch result declares records, the number of records its source wrote, and an answer
  whose one file holds nothing is read as empty by the request engine.
- A source that declares `period_need = "optional"` serves a request that carries no period. The
  computed recharge, the constant sea level and SHOM answer without a window, and SHOM falls back
  to the start and end dates its section declares.
- The trial pipeline of calibration is a Protocol of eight methods in
  `hydromodpy.calibration.runners.trial`, installed once by
  `hydromodpy.project.trial_pipeline.fill_trial_pipeline` and carried to each
  worker process of a parallel search as the dotted path of that installer.
- The TOML template, the JSON schema export, the field validator and the TOML loader take the
  root configuration as an argument (`generate_toml(root=...)`, `editor_schema(model_cls)`,
  `validate_field(path, value, root=...)`, `load_toml_with_base_config(path, root=...)`).
  With `root=None` the loader reads a file the way it is written.
- The dynamic flow example blocks of the TOML template moved from
  `hydromodpy.model.toml_examples` to `hydromodpy.config.toml_examples` (the
  function `flow_examples`), passed to `generate_toml`.
- `Run.hydromodpy_config` needs a run opened by `hmp.open` or by a Project. Catalog, `open_run_dir`
  and `Session` take `read_config`, the function that validates a sealed snapshot.
- Calibration methods resolve through the shared plugin registry,
  `hydromodpy.calibration.optim.optimizer.optimizers`. A third-party method joins through the
  new entry-point group `hydromodpy.calibration.optimizer`. Each method declares its options
  class on its adapter, and the `CalibrationMethodConfig` union is gone.
- `calibration.method`, the method of a phase, `steady_method` and `transient_method` are checked
  when the file is read. An unknown name is refused with the names this installation serves.

- A mesh engine declares the line families it ignores. With the catchment engine, [mesh.families] carries the five, the river trace is not asked for it, and the planner names the skip in the mesh notes. A family an ignored engine writes with a value other than `none` is refused at read, so is a point method for the recharge or the ETP under a lumped mesh, and a mesh engine deduction of the run is written in the resolved config when every engine the backend accepts meshes a lumped catchment.
- Without `[mesh] engine`, a global backend that accepts only lumped engines takes that engine, and the resolved config writes it.
- The wall-clock limit of a trial is now the optional property `wall_clock_limit_s` of the backend's options table, read beside the options the backend declares.
- A flow process entry without solvers reads the default of solver.backend, and the run template of a scaffolded project names no backend.
- The index takes the category of a solver from the run manifest. The index schema is now 13, so an older index is rebuilt.
- `Run.grid` answers for a global model, from its one-cell mesh.
- The watershed identity card writes the backend name as the run recorded it.
- The four transport tables lose their `parameters` level: `[transport.modflow6gwt.parameters]`, `[transport.modflow6prt.parameters]`, `[transport.mt3dms.parameters]` and `[transport.modpath.parameters]` become `[transport.modflow6]`, `[transport.modflow6_prt]`, `[transport.mt3dms]` and `[transport.modpath]`. `hmp doctor --fix-config` and a sealed read lift them, with the `_days` particle times. `[transport.modflow6_prt]` and `[transport.modpath]` stay experimental.
- The catchment preprocessing takes the DEM as a `dem_path` argument: `prepare_geographic_run`, `build_geographic_runtime_context`, `CatchmentDelineation`, the geographic cache fingerprint and the cache manifest. The fingerprint of a cache written before changes, so a cached tree is rebuilt once.
- The data overview takes its DEM from `[[data.dem.sources]]`. Without a DEM source it is refused with "No [data.dem] source configured".
- `HydroModPyConfig.model_validate` of a mapping that declares `[[data.dem.sources]]` accepts `kind = "dem"` with no validation context, as the file loader does.
- `hmp run` on a calibration or an overview file passes the `Environment` of the call (credentials, `--allow-host`, `--max-download-bytes`) through the dispatcher. `run_calibration` and `run_overview` check it against the folder of the file before they run, and `None` means `Environment.default()`.
- The data variables serve `source = "file"` and `source = "url"` through one dispatch of `SourceTable`. The hydrography `file` source no longer reaches the network fetch.
- The generic `file` and `url` sources refuse a selector they do not declare, or a period they cannot serve, before they read anything.
- The Geoplateforme download goes through `hydromodpy.core.io.fetch`, which owns the retries. It no longer resumes a stale `.part` file.
- `get_json` and `paginate_json` of the Hub'Eau client take the client as their first argument.
- `NativeSeries` carries one more edge than values, and the last edge is the end of the run. A step that starts before the run is cut at its start, so no water from before the run is counted.
- The linear reservoir declares `writes = ("discharge", "reservoir_storage", "budgets")`, the three outputs it fills. Its `locate_cell` and `top_active_layer` follow the `CellLocator` port.
- The old names `CustomCrossingsSource`, `CustomDemSource`, `CustomGeologySource`, `CustomLakeAbacusSource`, `CustomLakeBathymetrySource`, `CustomLakeGeometrySource`, `CustomLayerBaseSource`, `CustomSoilCapacitySource` and `CustomSubstratumSource` of `hydromodpy` are refused with their `File...Source` replacement.
- A configuration that fails to load names every fault it holds, not only the first. The type of the error and the exit code are those of the first fault, as before.
- Every HydroModPy error that refuses a document carries its diagnostics, and `to_dict()` lists them under `details` with their pointer, code and severity, not only `ConfigValidationError`.
- The checks of the `[[export]]` names and of the dates of `[[export]]` and `[display]` run when the file is loaded, with the other rules between sections. They give the same messages, the same `ConfigError` and the same exit code 14. A sealed run only warns of them, as it does of the checks against the solver. Step 0 of a run given a `HydroModPyConfig` already built runs every rule between sections on it again, so a section changed after the load is still refused before the solve.
- Two `[[export]]` blocks that write one file are refused at load only when the file does not depend on the name of the run. A `file` that takes the name of a group of fields or series of the run, such as `<run>_fields.nc`, is refused by the export before that block writes anything, and the earlier file is kept.
- The rules between sections of a project file are the rows of `CROSS_RULES` in `hydromodpy.config.cross_checks`, each with the sections it reads. The refusals and their sentences are those of the validators of `HydroModPyConfig` they replace, and the first refusal is raised in the same order.
- `hmp check --format json` writes `{"ok": ..., "diagnostics": [...], "workspace": [...]}`, each diagnostic with its pointer, code, severity, detail and a phrase in the language of `--lang`. The keys `kind`, `n_cases`, `summary`, `errors`, `warnings` and `experimental_keys` are gone. The number of cases of a `[sites]` project is printed by `hmp run --dry-run`.
- `hmp doctor --fix-config` reads the retired keys from the check codes, and says which old forms it cannot rewrite.
- `preflight_calibration`, `preflight_launch` and `refuse_what_the_preflight_refuses` give `Diagnostic` objects of code `calibration_preflight` in place of `PreflightFinding`, which is removed. The key sits in `path` as a dotted key such as `calibration.parameters.K`, and the text that followed a key in brackets, a phase name or the word bounds, opens `detail`. The refusal of a launch carries its error diagnostics in `ConfigError.diagnostics`, with the same message.

- The modules of the data variables are `variable.py`, and their classes end in `Variable` instead of `Manager`. `hydromodpy.data.managers`, which was private, is `hydromodpy.data.families`, and `DataManagersRuntimeLoader` is `DataLoader`. The old module path of a variable is refused with the new one named.
- `hydromodpy.lock` records the source, the product and the licence of each input, and the user files the configurations declare, the cases of the current plan of a `[sites]` project included (schema `hydromodpy.lock.v2`). It has no `[binaries]` and no `file_mtime`. A lockfile `hydromodpy.lock.v1` is refused. Write it again with `hmp data lock`.
- `hmp lock update` is now `hmp data lock`, and `hmp lock verify` is `hmp data lock --check [--strict]`. The old forms are refused with the new one named.
- `hmp data prune` never removes a file that a sealed run, a kept trial or a lockfile cites, and names it. It reads the digests from the runs of every project of the workspace, and it removes nothing when the inputs of a run or a lockfile cannot be read. The guarantee is held by `hydromodpy.project.data_cache.prune_data`.
- A cached file whose size or date changed is fetched again only when its sha256 changed, so a copy of a workspace by `cp` no longer fetches its files again.
- A data request, and a call of a DEM, geology or crossings variable without a data folder, no longer cache a download under the user cache of the machine. The file goes under the data folder of the call, `data/` of a project without a workspace, and a call that has none is refused with a sentence that says so. The user cache (`HMP_CACHE_HOME`) holds no input data any more, only the solver binaries, the downloaded examples and the code fingerprints.
- A file of the user is read where it lies and is no row of the data cache. A copy made from it goes under `data/blobs/<variable>/file/` (it was `blobs/<variable>/custom/`) and has no sidecar. The sidecar a user writes beside such a file may name only its source and its licence.
- In frozen mode, a user file that `hydromodpy.lock` does not pin by path and digest is refused when it is read.
- A station chronicle is written beside its name and renamed in place under the file lock of its station, so two cases of a `[sites]` launch that fetch one station leave one file and one sidecar.
- The machine output of `hmp data ls` is `hmp.data.ls.v2`. It has no `id`, `file_mtime`, `is_custom` or `file_path`, and gains `product`, `path` and `license`.
- `hmp data restore` puts the files and their sidecars into `data/` of the workspace by default, not `data/imported/`.
- `hmp workspace clean --data-cache` removes `data/blobs` and the data cache database of a pre-release with its journal and lock. It never removes the sidecars or the files they describe.
- The geology legend of the catchment report falls back on the GeoPackages of the BRGM in the data folder of the run, no longer in the user cache.
- Two runs are identical when their request, the digest and state of every input, the code, the solver binaries and the numeric packages agree. The address of a URL and the path of a file no longer count. A run that a pre-release would have skipped runs once again.
- `identity.config_hash` of a seal and the hash of a calibration session now hold the solution key (request, inputs, code, solver binaries, numeric packages).
- A configuration given as a dict or JSON text needs `base=`, and the current folder is never used. JSON text is read as a file is, with the same refusals.
- `HMP_PROJECT_ROOT` is no longer read. Pass `-w`, `--base` or `base=` instead.
- Project and run names follow one rule: lower case letters, digits, `_` and `-`, forty characters at most, no doubled `_` and no name Windows reserves. A name written otherwise is refused with the name to write. A name the code makes from a file stem, a validation case or a site and a recipe is folded to it.
- A run claims its directory first, then writes `request.json` and `config.toml`, resolves its inputs and writes its request id in `outcome.json`, and only then looks for an identical completed run. A run given back as identical leaves no directory behind, and `if_exists = "fail"` is read after that search.
- A run asked to resume whose configuration changed since its checkpoint is refused with `ResumeError`, which names the sections that moved. A plain relaunch under the same name starts over.
- `outcome.json` of a calibration session omits `request_id` while it has none.
- `hmp run` names the run of a file without `[simulation].name` from the file name, as the API does (`run_unnamed.toml` gives `unnamed`).
- `--set export=[]`, a top-level section given without a dot, is applied as a path again.
- `outcome.json` carries `request_id` once the inputs of an attempt are resolved, and a retry whose request changed starts over. A retry that is given back as identical puts back what the attempt before it was asked.
- `config.toml` of a run is written once, at the claim, so a run that fails before the mesh can be resumed. `config.resolved.toml` is written by the prepare step.
- `hmp spinup`, `hmp calibrate`, `hmp check` and `hmp config targets` take the project `-w` names as their base by argument, and `hmp run` also takes `--base`. `-w` and `--base` are passed to the sub-processes that run a case.
- A plan names its cases after the site and the recipe folded to a run name. Two cases that fold to one name, or a name over forty characters, refuse the plan.
- `hmp calibrate` with `--set`, `--overlay` or `--case` reads the changed document once and writes no copy of the file. `--dry-run`, `--list-phases` and `--expand` read its `[calibration]` section only, as they read the file.
- `hmp.check` takes `base=`, and a document in memory is refused without one.
- Validation run names are forty characters at most.
- `hmp run --format json` gives the mesh summary of a run that built a mesh in `result` again, as a pre-release did.
- The documentation describes the run request, the base of relative paths, `request.json`, the request id in `outcome.json`, the claim at the start of a run, the run name rule and the Docker command.
- Every mesh engine goes through the store, not only the triangle engine. A mesh cached by a pre-release under `.hmp/mesh_cache/` is no longer read and can be deleted.
- A calibration trial that does not change the soil parameters no longer runs the soil reservoir again.
- `hydromodpy.mesh.cache` is `hydromodpy.mesh.stored`.
- `hmp publish --package --with mesh` copies the mesh products the runs cite into `products/` of the package, and `hmp project import` installs them under `.hmp/products/`. The `mesh_cache/` of a package written by a pre-release is skipped and counted.
- The conditioned DEM, its directions and its accumulation are a product of the store under `.hmp/products/`, shared by the runs of a project. A resume reads them from the store and delineates the catchment again.
- `hydromodpy.catchment.preprocess.geographic_cache` is `hydromodpy.catchment.preprocess.geographic_tree`, and `hydromodpy.data.schemas.dem` is `hydromodpy.catchment.terrain.dem_contract`.
- The regional chain routes a DEM declared conditioned as it is, and `dem_correc_type` reads `provided`. The solver still fills its own grid template with `fill`, because a conditioned DEM brought to a coarser grid has depressions again.
- `hmp run --resume` refuses a run whose request changed since it stopped, an input or the state of a window included. A plain `hmp run` starts it over. When the configuration changed, the refusal names the sections that moved.
- The two fixes of a restart, the head read in double precision and the lake stage carried by a cyclic spin-up, declass a run of a pre-release only when it started by `[flow] restart_from` or by a cyclic spin-up beside a lake. Every other run of a pre-release keeps its label.
- The frozen data mode is an argument of the run, no longer a state of the process, so two runs of one process no longer share it.
- The wall time of the solve is no longer a row of `metrics.parquet` nor of the seal. It is `SolverRun.solve_s`, a solve line of `profile.json`, and the pipeline state no longer carries `wall_seconds`. The campaign summary and the catchment report read it from `profile.json`, and from the seal or `metrics.parquet` for a run of a pre-release.
- MODFLOW 6: a run that restarts from another one, and each window of a chain, starts from the head in double precision (binary start array), and its lake and reach stages are written with all their digits. Heads move by about 1e-9 m and lake stages by up to 5e-9 m.
- MODFLOW 6: a cyclic spin-up starts each cycle from the final lake stage of the cycle before, the main run starts from the last cycle, and the loop settles only when the lake stages have settled with the heads. A lake under `spinup_cyclic` is no longer refused.
- MODFLOW 6 with SFR storage: the stage of each reach at the end of a run is kept in `final_state/` and given back to the next run or window as `INITIALSTAGES`.
- A run and a job write one seal, manifest_version 4, with a profile. A seal of a pre-release is refused with its sentence.
- The identity block carries solution_key, request_id and solver instead of config_hash, in the seal and in every file that leaves a run. simulation.parquet no longer has a config_hash column.
- A replay no longer refuses a moved default nor warns only on another solver binary: both go in its lineage, with the class of the replay.
- `hmp run <run>/config.toml --frozen` no longer replays a run; use `hmp replay <run>`.
- The results modules manifest, record, checks and run_identity, now named `label`, live under `hydromodpy.results.record`, and lineage under `hydromodpy.schema`. `hydromodpy.results.identity` stays where it was.
- The value digests of a seal cover `simulation.parquet` and `parameters.parquet` too, and leave out the solve-time row of `metrics.parquet`, which is a wall clock.
- A replay of a run sealed by a pre-release lists the `final_state/` arrays and the `mesh/open_water` and `mesh/catchment_cells` masks that version did not write under `added` without classing the replay as a deviation, and reads its flat `concentration` as the one species of the replay.
- A difference a replay cannot measure (two shapes, two NaN masks, a zero norm) is written with null measures and its reason, never as `Infinity`. A seal is strict JSON.
- A replay that read the mesh sealed beside its source seals those bytes in its own `mesh/`, and a sealed mesh whose bytes no longer match its seal is rebuilt. A run with a sealed mesh is still found identical to a later request, and can still be shared.
- A job seal of a later or an earlier `manifest_version` is refused with the sentence that says to upgrade or to run again.
- The RO-Crate view gives each property value of a run its own `@id`, as the RO-Crate library requires.
- Each line of `published.jsonl` says `kind = "copy"` or `"delivery"` (`hydromodpy.published.v2`); a line written by a pre-release is refused.
- `hmp publish` removes `deliver_to` from `config.toml` and `config.resolved.toml` of a copy; `exports/index.json` no longer records it; `deliver_to` is refused in a `[sites]` project.
- `trials.jsonl` writes one line per event, schema `hydromodpy.trial.v3`: `proposed` when the optimizer asks, `finished` with the cost, its components, the rule and window they were scored under, and the time of each step, `linked` when the trial becomes a run. A reader keeps the highest event of each trial. A journal of a pre-release still reads.
- A calibration trial that moves only K or Sy reruns the previous trial of its lane through MODFLOW 6 `rerun` instead of building the model again. The cost is the same to the last bit.
- Each `trial_series/*.parquet` file carries `hmp.schema_version = hydromodpy.trial_series.v1` and `hydromodpy_version` in its footer. A file without the key reads as v1, the form written by a pre-release.
- `TrialOutcome` takes an optional `profile`, the time of each step of the trial.
- A calibration writes the scored series of every trial by default (`persist_trial_series` is true).
- `hmp workspace init` writes `edition = "2.0"` in the `project.toml` of the example project.
- A kept calibration trial keeps only the budget terms of its criterion and draws no figure; the best of an earlier phase keeps what the project asks.
- `hmp campaign promote <case> --trial N` solves a kept trial again when `hmp catalog gc` removed its fields, and leaves its folder under the session.
- A run is skipped only for an identical run of its level or above.
- The four criterion modules of `results/derive/stream` (`network`, `extent`, `heads`, `geometry`) and `calibration/metrics/downslope_network` are now `hydromodpy.catchment.stream_network.{network,extent,heads,geometry,cost}`. The visible-flow words and the provenance codes of a validity map are in `hydromodpy.core.scoring.stream_defaults`.
- `routed_discharge` and the private flood of the descent are gone. `route_release_to_discharge` and `priority_flood` of `hydromodpy.catchment.drainage` are the one routing and the one flood.
- Rule 6 of the repository now holds `catchment/stream_network` and `core/scoring`, with a table of exceptions that can only shrink.
- The stream criterion reads each of its inputs once, through `hydromodpy.results.derive.stream_network.criterion_inputs`. A figure drawn from a run takes the solver centers, the open water, the outline and the mean recharge the trial scored, so it draws the partition behind the reported number. A run that kept no mean recharge, or no `mesh/open_water`, is refused with a sentence that says to replay it, or to set `tau_specific_ratio = 0`.
- `frac_minimal_outside_maximal` in the trial journal is read on the scored cells, inside the catchment, active and off open water. With 1 % of open water it goes from 0.6883 to 0.6842. No value of `metrics.parquet` changes.
- `StoredBasin` is a frozen dataclass read by one function, `basin_of_group`, for the run views and for the catchment aggregation alike.
- `hydromodpy.results.score` is the one pairing of a simulated series with its observations: `pair`, `score`, `score_metric`, `score_timeseries`, `read_timeseries`, `calibration_rules` and `score_run_under_its_rule`. The calibration trial and the sealed run both call it, so they pair the same series bit for bit. `score`, `score_run` and `HEADLINE_METRICS` leave `hydromodpy.results.metric_rule`, which keeps the rule and score types.
- A run a session promoted gains in `metrics.parquet` one set of rows per calibration period of its seal, with `window_role = calibration` and `metric_rule_version`, written before the seal. The headline rows do not change.
- `calibrated_by` in the seal gains `rule`, the metric rule version of the cost, and `components`, the parts of that cost without the validation cost. The block keeps `hydromodpy.checks.v2`.
- Labels follow rule 3. A promoted run is calibrated or evaluated only when a window was scored: a calibration period, the headline window with enough samples, or the state of a steady run with a finite cost. A transient run promoted without one is exploratory, with the reason `no_scored_window`. A parameter on a bound adds the reason `bound_reached` to any label. `LabelResult.causes` holds coded reasons with an English and a French sentence, and `LabelResult.reasons` gives the English ones.
- The licence of a run is the roll-up of the licences of its `inputs.json` entries, each read from the sidecar of its file. A loaded record no longer takes the licence of its provider by slug.
- `phrases.toml` also holds the label, label reason and check state phrases, and `hydromodpy.schema.phrases` is its one reader, with the languages in `LANGS`.
- The project index `.hmp/index.duckdb` is written by one process at a time under `.hmp/index.duckdb.lock`, in DuckDB blocks of 16 KiB. Opening a project builds a missing or older index instead of refusing. `metrics.metric_name` is now `metrics.metric` in the index and the pair comparison, and `cases.bytes` holds the size of each directory, measured again when `figures/`, `exports/` or `report/` gains a file. A sealed run no longer fails when another process holds the index lock or the index does not open: it warns, names `hmp catalog reindex` and is read from its directory. A read of a `Project` never waits for a writer of the index: it opens the published index at once, and opens it again when another process rebuilt it since. `hmp catalog show` lists the copies of a run.
- The ledger of `figures/` and `exports/` is locked on every system, without `fcntl`, and a record whose lock was taken back meanwhile is refused instead of written. A stale lock is taken back by one process at a time and only when it is still the file judged stale, so a fresh lock is never removed.
- `hmp publish` takes the results (`fields.zarr`, `tables.parquet`, `final_state/`), the inputs with `INSTALL.toml`, the sealed mesh and `products.json` along by default and writes `.zenodo.json` beside the RO-Crate. `--without results` and `--without inputs` leave them out; `--with` goes with `--package` only and is refused for a copy. `publish` and `publish_project` carry both by default, and `publish_project` returns a `PublishedProject` with its copies and the runs it left out.
- `hmp publish` refuses a replay that is not classed bit, and `hmp publish .` leaves it out and names it under `left_out`.
- `hmp publish` of a run with its inputs prints `hmp replay <copy> -w <project>` as the line that replays the copy.
- `Project.publish` takes no `with_` any more: a summary carries no results and no inputs.
- The trash warns only for a run that has published copies; a delivery alone does not count.
- The catchment series count the inflow and the outflow of each element (layer, cell) on its own, where they summed the layers of a cell first. The discharge does not move (register entry `basin_budget_split_per_element`).
- A plan keeps its cases and the cells of their sites in `plan/<hash>/cases.csv` beside `plan.json` (schema `hydromodpy.plan.v2`), where a pre-release wrote `sites.parquet` and `cases.parquet`. The hash of a plan now starts from its schema, so every project gets a new hash. A plan of a pre-release is refused with the command that writes it again, `hmp project plan`.
- The eight modules of `hydromodpy/project/launch/sites/` are one module, `hydromodpy.project.launch.plan`, with the same public names. `BindingError` and `TableError` are now `SitesProjectError`.
- A column of the sites table named like a column the plan writes for each case (`case_id`, `recipe`, `config_hash`, `config_path`) is refused with the name to change.
- `cost_margin.root_interval` of `hydromodpy.calibration.optim` takes a mapping from the search variable to its cost instead of a list of pairs.
- The runoff warnings of a calibration discharge and of the catchment series are logged at each call, so a calibration logs them once per trial.
- Figures and data exports of a run are written after its seal and carry the label of the day. The steps end with `derive`, `export`, `seal`, `display`.
- The footer of a figure reads `<label>, rule <n>, <date>` after the site, period and version, and `unlabelled` for a directory without a seal.
- A figure or an export that fails after the seal leaves the run sealed and `completed`. The command exits with the display or export error and names `hmp viz show` or `hmp export`.
- A figure declares its subject, `run`, `session` or `runset`. A session figure asked for on a run draws the session that promoted it. `hmp.figure` takes a run, a session or a set of runs, and `hmp viz list` shows the subject, so the JSON output of `viz list` and `viz list run` is at version 2.
- The calibration figures (convergence, trace, landscape, pairplot, trial distribution, objective surface, progress, bisection bracket trace, parameter cost profile, downslope distance crossing, matching card) draw a `Session`, and `ensemble_band` draws a `RunSet`. The y label of `calibration_convergence` reads `cost`, the name of the cost column of the trial journal.
- A figure handed an object of the wrong kind, a run for a session figure or a list of runs for `ensemble_band`, is refused with a sentence that says what to pass, and a session figure refuses a session that recorded no trial before drawing. The subject is never listed as an option of a figure.
- `hmp show RUN --report [--overview RUN] [--preset research|management] [--lang en|fr] [--station ID] [--strict]` reads a sealed run. `report.json` replaces `block_report_manifest.json` and `block_report_postflight.json`, and the JSON output of the command is at version 2 (`html_report`, `report_json`, `missing`).
- `hmp.report` and `hmp report render` write the session report through `hydromodpy.project.report.report_session`.
- The session report is written for a session of several cases and when a best run does not open. A table lists each case with its best run, and a best run that does not open is named there with the reason. The figures of the best run of each case are drawn, named `<case>_<figure>.png` when the session holds several cases.
- `hmp show SESSION` and the session report print again the project, the cost name, the best run, the stop note, the start, the end and the duration of the session.
- The management sheet takes its headline score from the seal (`record.score`), not from the first row of `metrics.parquet`. Its table and figure titles, its headings and its frame are in the language of the sheet, and the sample count is an integer. The score tables of the reports say the window of each score.
- The method block of a report shows the label once. The research report lists again the reference configuration, the geological codes of the catchment, the reference segments, the DEM extraction threshold, the forcing origin and the four comparison figures of the reference and the DEM network.
- The data overview page shows again the workflow, period, workspace, catchment area and definition, the hydrography objects, sources and period, a station count per family, the mean recharge, the pumping, the wells, the sources of the hydrography and of the recharge, the series of piezometry, intermittency and water quality, and the paths of its files.
- The data identity card of the overview counts each station once. A station that gives one record per parameter, in water quality most of all, used to count once per record.
- The report engine removes from `figures/` only the copies it made on a former call, listed under `copied` in `report.json`. A figure already in `figures/` stays in place, and a copy never overwrites a file it did not write.
- `hydromodpy` exposes fifteen typed verbs and five objects. Every verb takes text, numbers, paths or mappings and returns a value with `to_dict`, a path or diagnostics. The verbs live in `hydromodpy.project.api`.
- `hmp.run` returns the `RunOutcome` of the run; `RunOutcome.open()` gives the `Run`.
- A verb never looks for a project above the working directory; a name is read in `workspace=`, else the reference is a path.
- `hmp ls`, `hmp show`, `hmp diff` and `hmp check` read and check. `hmp catalog ls`, `show`, `diff`, `point` and `rank`, `hmp viz`, `hmp report`, `hmp config check`, `hmp project show` and `status` are refused with the command that replaces them.
- An exception carries its category, and `hmp` maps the category to its exit code. No exit code changes.
- `Comparison.table` gives the headline scores of the compared runs side by side, and replaces `compare_pair`.
- The project log `.hmp/logs/hydromodpy_debug.log` is written by each run as a second sink of its context, rotates at 8 MiB and keeps three old files. `LogManager.set_simulation_log` and `setup_simulation_log` are gone.
- `hydromodpy.display.style.apply_theme` is replaced by `theme_rc(name)` and `themed(name)`, and `hydromodpy.display.runs.matplotlib_backend` by `rendering(theme)`; both hold a render lock for the length of one render.
- Importing `hydromodpy` sets `PROJ_DATA` once, for the CLI and for Python alike.
- `hydromodpy.project` imports nothing. `Project` is read in `hydromodpy.project.facade`, `ProjectRunner` in `hydromodpy.project.runner` and the accessors of a project in `hydromodpy.project.accessors`.
- `hmp.results` and the other packages no longer open from the top level; `import hydromodpy.results` gives them.
- The help of `hmp run --resume` names the window form `<chain>_w<N>`.
- `hmp check` and `hmp.check` collect the warnings of the sections per call, in a sink that belongs to the calling thread, so two checks in two threads, or a check beside a run, keep their own warnings and never change the warning filters of the process. A warning of a third-party library raised during a check is no longer a diagnostic and follows the filter of the process. A check of a whole document of example 04 takes about 8 ms warm instead of about 10 ms.
- A lake writes the storage term of its water balance as the series `lake_storage`, negative when the lake volume rises as in MODFLOW 6. The name `storage` now names only the budget field of the aquifer. No value changes.
- A lake that still writes `stageinit` is refused with a sentence that names `initial_stage`, the key that replaces it.
- MODFLOW 6 PRT refuses a flow model whose TDIS declares a token that is not a time unit, as the readers of a run do, instead of reading its times in seconds. A model that declares no unit still runs in seconds.
- The port tests live in `tests/ports/`, one file per port registry, and the refusal tables in `tests/refusals/`. The solver port test builds, solves and extracts every shipped flow on every mesh engine it accepts, plays every transport behind its flow, and builds every boundary a flow supports. A missing solver binary is a skip unless `HMP_REQUIRE_BINARIES` is set. The figure port test asks every preset, special figure and variable of four subjects, and each one draws or is refused with a sentence.
- The architecture gates of `tests/unit/architecture/` are folded into `test_layers.py`, `test_run_path.py` and `test_surfaces.py`.
- Seven modules over 1,500 lines are cut by concept, and a name is read from the module that defines it, with no re-export left behind. `hydromodpy.calibration.config` keeps `CalibrationConfig` and moves its terms to `config_terms`, the matching network to `config_network`, the outputs to `config_outputs`, the protocol, parameter and objective blocks to `config_objective` and the phases, uncertainty and aggregate to `config_phases`. `hydromodpy.calibration.preflight` moves the report lines and `finding` to `preflight_report`, the network checks to `preflight_network` and the search helpers to `preflight_searches`. `hydromodpy.calibration.runners.staged_runner` moves its tables and method sentences to `staged_report`, and `runners.search` moves the journal extras to `search_record`. `hydromodpy.config.cross_checks` moves the trait uses and the solver refusals to `config.solver_supports`. `hydromodpy.results.zarr_store.zarr_writer` moves the writes of the mesh, descent, topography, time, CRS and geographic raster to `geometry_writer`, and `write_array` is its public name. `hydromodpy.solver.modflow6.build` hands the recharge, drain, constant head, well, lake, flow barrier, SFR and mover steps to the modules of `builders/` that build their package (`build_recharge_and_evt`, `build_drains`, `build_constant_heads_and_wells`, `build_lakes`, `build_flow_barriers`, `build_sfr`, `build_mover_and_output`, `build_storage_package`), and `write_sidecar` lives in `builders/sidecar.py`.
- `hydromodpy.results.derive.stream` is now `hydromodpy.results.derive.stream_network`. `hydromodpy.cli.helpers` is cut by concept into `hydromodpy.cli.exit_codes` (the exit codes, `exit_code_for`, `fail`, `refuse`, `confirm`), `hydromodpy.cli.refs` (the workspace, the project and the TOML file a command is given), `hydromodpy.cli.conventions` (verbosity and the `--overlay` and `--set` overrides, beside the parent parsers) and `hydromodpy.cli.profiling`. In `hydromodpy.data.common`, `geo_helpers`, `unit_helpers` and `io_helpers` are now `geometry`, `units` and `files`. `hydromodpy.solver.modflow_common.flow_adapter_helpers` is cut into `flow_run` (options, build, run, read back, final state) and `listing` (the listing file, the budget discrepancies and the XT3D hint). No module is named with manager, handler, provider, service or helper any more.
- A package `__init__.py` no longer re-exports a name, and the seven lazy `__getattr__` of `config`, `core`, `core.units`, `data`, `results`, `solver.boussinesq` and `solver.modflow_nwt` are gone. Import a name from the module that defines it. A few of the paths that changed: `hydromodpy.results.run.view` for `Run`, `hydromodpy.results.catalog.facade` for `Catalog`, `hydromodpy.config.hydromodpy_config` for `HydroModPyConfig`, `hydromodpy.core.time.window` and its neighbours for the names of `core.time`, `hydromodpy.core.units.quantities`, `time`, `parse` and `types` for the names of `core.units`, `hydromodpy.core.workspace.config` for `WorkspaceConfig`, `hydromodpy.solver.modflow_nwt.nwt.nwt_solver` for `ModflowNwt`. The facade `hydromodpy` is unchanged.
- The code that stood in the command line modules is now in the library, under public names. `hydromodpy.project.runner.resume_target` reads the frozen configuration of `hmp run --resume REF`. `hydromodpy.project.data_cache.verify_frozen_inputs` (and `FrozenVerificationError`) checks the lockfile of `hmp run --frozen`. `hydromodpy.results.storage.attempt.close_attempt_of_process` closes the attempt of a process that died. `hydromodpy.project.doctor` holds the rows of `hmp doctor` (`build_report`, `probe_workspace`, `probe_toml_workspace`, `probe_result_storage`, `cross_catalog_checks`, `lifecycle_checks`, `prt_checks`, `findings_of`, `refusal_of`). `hydromodpy.project.show.show_target` and `Target` name what a reference of `hmp show` is. `hydromodpy.results.catalog.listing.list_runs` and `simulation_facts` read the runs of `hmp ls` and the facts of `hmp show`. `hydromodpy.project.compare.compare_folder` names the folder of `hmp diff --to`. `hydromodpy.project.report.regen_run` writes again what the ledgers of a run record. `hydromodpy.results.export.publish.campaign_members` and `replay_line` serve `hmp publish`. `hydromodpy.results.record.manifest.replay_of_run` reads the replay block of a seal. `hydromodpy.project.calibrate.route_calibration` is the one place that checks the environment, reads the declared phases, refuses an unknown phase and runs the preflight for `hmp run`, `hmp calibrate` and `Project.calibrate`, and `promote_trial` is the library call behind `hmp campaign promote`. `calibration_plan` takes `source=` and `case=` for a configuration held in memory. The commands print the same text and the same JSON as before.
- `hmp completion SHELL` prints the script of argcomplete, which asks `hmp` for its commands each time you press TAB. `hmp completion --argcomplete` is refused with this form. The listing commands (`hmp ls --plan`, `site ls`, `project log`, `workspace list`, `data ls`) take their columns from `OUTPUTS` of `hydromodpy/cli/output.py`, which gains `print_table`, `table_cell` and `row_fields`. `fill_trial_pipeline` is no longer called by `hmp` itself: each library entry that reads the trial pipeline fills it (`route_calibration`, `promote_trial`, `rerun_config`).
- Fifteen thin variables of `hydromodpy.data.variables` are four flat modules, and their classes keep their names. `hydromodpy.data.variables.sim2_series` holds wind, humidity, runoff, soil moisture and temperature, `forcing_series` holds radiation, ETP and precipitation, `lake_series` holds lake levels, inflow, outflow and withdrawal, `user_rasters` holds soil capacity, substratum and layer base. `from hydromodpy.data.variables.wind.config import WindConfig` is now `from hydromodpy.data.variables.sim2_series import WindConfig`, and the same for the `variable` module and the other fourteen.
- `DataManagersConfig` is now `hydromodpy.data.loading.config_schema.DataConfig`, `SUPPORTED_DATA_MANAGER_TYPES` is `DATA_VARIABLES` and is derived from `VARIABLE_SPECS`, and the JSON schema of the `[data]` section names `DataConfig` in its `$defs`. The run messages say "Data variable" and "Failed to load data variable" in place of "Data manager". The published description of the `data-request@1` process carries the same `$defs` rename and the new descriptions, so the fingerprint of its `data` input moves, and its version stays 1.0.0 because it accepts and refuses the same documents.
- `VARIABLE_SPECS` is the one registry of the 28 data variables. It holds the columns of the folder `data/<variable>/` (`category`, `kind`, `unit`, `label`, `file_prefix`), and `hydromodpy.data.workspace.scaffold.VARIABLES` with its own `VariableSpec` are gone. `hydromodpy.data.workspace.scaffold.variable_folders()` lists the folders.
- A type that had one implementation is now that class, and the module that only held its Protocol or ABC is gone. `Figure` is `BaseFigure`. `CatalogBackend` (`hydromodpy.results.catalog.ports`) is `DuckDBBackend` of `hydromodpy.results.catalog.adapters.duckdb`, so `Catalog.backend` is typed `DuckDBBackend`. `SimulationStore` (`hydromodpy.results.catalog.protocol`) is `RunStore` of `hydromodpy.results.storage.run_store`. `DomainLike` and `FlowModelLike` (`hydromodpy.solver.base.protocols`) are `Domain` of `hydromodpy.model.domain.domain`, and `Modflow6` or `ModflowNwt` for the flow run. `FieldDiscretization` is `WeightedAverageFieldDiscretization`. `ProcessSpatial` (`hydromodpy.model.process_spatial`) is folded into `Flow`, so a new process no longer subclasses it. `BoussinesqRuntimeBackend` is the runtime module itself, `BoussinesqForcingSolver` is `Boussinesq` and `SupportsHasField` is `Run`.
- Conventions written once. `coerce_length_series_to_m` and `forcing_units` live in `hydromodpy.core.units.quantities` and the MODFLOW 6 and MODFLOW-NWT builders read them there. `ITMUNI_TO_SECONDS` of the MODFLOW-NWT pre-processing gives way to `seconds_per_itmuni`, and the particle `_DAYS_PER_UNIT` to `factor_to_seconds(unit) / SECONDS_PER_DAY`, so an unknown ITMUNI code or tracking unit now raises the `ValueError` of `core.units` where it used to count as 1. `SECONDS_PER_DAY` of `hydromodpy.results.derive.recession` is read from `hydromodpy.core.units.quantities`. `naive_utc` of `hydromodpy.results.derive.time_alignment` is `naive_timestamp` of `hydromodpy.core.time.period_aggregation`. `run_edges` of `hydromodpy.display.figures._instant` is `run_period_edges` of `hydromodpy.results.derive.time_alignment`. `CUSTOM_PROVIDERS` of `hydromodpy.project.exchange.share` is `USER_PROVIDERS` of `hydromodpy.results.export.project_package`, and `USER_PROVIDERS` of `hydromodpy.workflow.replay_checks` is `REPLAYED_FILE_PROVIDERS`.
- The MODFLOW 6 relay `resolve_flow_property_arrays` of `hydromodpy.solver.modflow6.support.property_mapping` is gone: call the one of `hydromodpy.solver.modflow_common.property_mapping` with `properties=MODFLOW6_PROPERTIES`, which gives the flat arrays `build.py` reads. The titles of the matching card show the stage name with spaces, `Stage 1 - root search`.
- On Windows a project folder longer than 99 characters is refused by `hmp project new`, run claims and name reservations before anything is created, because a project writes paths up to 160 characters below it and MODFLOW 6 and DuckDB open none longer than 259.
- The solver binaries are looked up in the folder `HMP_BIN` names when it is set, for every run, the MODFLOW 6 library included, and `hmp install-binaries` without `--to` fills that folder. A run never downloads into it.
- The hard links of the launcher lease, of a replay from a copy and of the sealed mesh fall back to a copy that never overwrites, on every system.
- A geographic feature file and a MODFLOW 6 output keep their names on every system. The length is held by the project folder check.
- The path destination of a delivery writes through extended-length paths on Windows.
- A Boussinesq run names its solver folder and the `model_name` of its solver summary after the simulation, as the MODFLOW backends do, where a pre-release wrote `flow_main__boussinesq`. No value of a result changes.
- Each package and each port of `hydromodpy` has one short README, checked by `python -m tools.docs.check_readmes`. Sixty folder READMEs left, and what they said moved to the package pages or to the module docstrings.
- A docs page names a TOML key only through the `toml` role, so the card generated from the model is the one place that gives its default and unit.
- The docs no longer send a file that only a pre-release of 2.0 wrote to `hmp doctor --fix-config`. Such a file is refused, and the message names every such key it holds with its current name. This version does not rewrite the file.
- The tests index lists the real folders of `tests/` as tiers: `scenarios`, `refusals`, `ports` and `processes` join, `contract` leaves.
- Pytest markers `whitebox` and `windows` replace the hand-written lists of Whitebox test files and the Windows `skipif`; `HMP_REQUIRE_WINDOWS` turns a skipped Windows test into a failure.
- The `test` extra asks `coverage[toml]>=7.10`, which `patch = ["subprocess"]` and the removal proof need.
- The base install no longer pulls `contextily` or `h5py`, which no module of the package imports. The `fair` extra keeps `pystac` alone, and `rocrate` and `stac-validator` move to `test`, where the conformance tests use them. The `performance` extra drops `polars` and `uuid-utils`, and `dev` adds `mypy`. Building from source needs setuptools 77 or later, the first that reads the SPDX licence string.
- The Docker image carries `NOTICE` again, and `NOTICE` names the TeX Gyre Heros fonts the wheel ships. ruff is pinned to 0.17.6 in the `dev` extra, the pre-commit hook and the CI, and gitleaks moves to 8.30.1 in both.
- 6 122 unit test functions leave `tests/unit`, 73 637 lines of 336 027, and no file is removed. Each line and each branch of the library that one of them ran is still run by at least two other unit tests, and the unit suite covers the same 116 419 lines and 31 569 branches as before. A test that compares a number within a tolerance, a test named for a sign, a unit, a sentinel, a budget or an analytical solution, and the last test of a file stay whatever the coverage says. Equal coverage is not equal detection: two tests that run the same lines with different values do not check the same thing.
- The unit tests are rewritten so that one file tests one source module and reads from top to bottom: a docstring that says what the module computes with its units, the small physical cases, the tables of cases with one row per case, the refusals last. `tests/unit` goes from 262 390 to 236 605 lines and from 1 335 to 1 274 files. Of the 9 855 test functions left, 1 571 keep a name of more than seven words, against 10 861 of 16 805 before, the `class Test...` wrappers go from 659 to 10 and the files named after a sentence from 105 to 5. Every case still runs (19 033 against 18 672) and the unit suite covers 116 425 lines and 31 570 branches, 6 lines and 1 branch more than before. The docs, the Boussinesq smoke scripts and `tests/TOLERANCES.md` name the new files.
- 118 helpers, fixtures and tables of `tests/` that no test called any more are removed, 1 078 lines in 64 files.
- 923 unit test cases are added on the science kernels (stream network, drainage, units, time, scores, mesh engines, the MODFLOW 6 and MODFLOW-NWT builders, Boussinesq outside PETSc, the linear reservoir). Each one checks a value. The unit suite runs 1 177 more lines and 875 more branches of the library, 117 596 lines (93.3 %) and 32 444 branches (86.6 %), and loses none.
- A sample of 3 500 mutants of the science kernels, 7 % of the 48 403 that the removal above could concern in 153 modules, is played against the unit tests of before the removal and against those of now. 69 survive now and were killed before, and 38 more end in an error now and were killed before, each time by a removed test. The 33 test functions that killed them are back, 548 lines in 28 files. The 69 and 35 of the 38 are killed again by a named test, and the last three break the import of their test file. The other mutants are not played, so about 2 % of them may still go unseen.
- The Boussinesq regression goldens refresh `final_recharge_rate_m_s`, the final recharge of a run, because the cells with a fixed head carry no recharge: the mean moves from 3.4722e-08 to 3.3854e-08 m/s on the fast strip (6 cells of 240) and from 1.15741e-08 to 1.14294e-08 m/s on the divide case (3 cells of 240). The comparison of that field is relative now. The fix is the row voronoi_nwt_boussinesq_fixes_2026_10_09 of hydromodpy/schema/changes.toml.
- `hmp publish` no longer ships a station registry (`<variable>_custom_LOC.csv`) as a file of the package. The rows the run read still travel as stations and are merged, so importing into a workspace that already holds its own registry no longer refuses with HMPY.E809.
- Soil reservoir defaults: `alpha` goes from 0.6 to 0.45 (FAO-56 table 22, cereals and maize). `flow.sinks_sources.etp.extinction_depth` goes from 1 m to 2 m. A file that writes these keys reads as before.
- The soil reservoir gives each SAFRAN cell its share of the catchment in the basin mean it prints. Without a catchment polygon, cells keep equal weight. The grids given to MODFLOW 6 do not change.
- Each stored format declares the oldest version that reads it. Every later 2.x reads every run of this version.
- A calibration with no pin on the protocol follows 1.3. The map is cut to the catchment and the network is rasterized from the heads of the observed streams.
- A tie on the cost in the last phase of a search promotes the trial that the search answered.
- A date written on a stamp belongs to the period `(s, e]` that the stamp closes.
- A calibration goes through `hmp.calibrate`. Overrides go through `set=`. `Project.run` is now `Project.launch`. A name that left is refused with its new path.
- A boundary condition is active when its table is declared, and `enabled = false` turns it off. Boussinesq and PETSc settings are written under `[solver.boussinesq]`, and the discriminator is `kind` everywhere.
- On the command line, `-w` works on every verb, and `hmp campaign` holds the verbs of a plan of cases.
- A budget flux is negative when water leaves the aquifer, for every solver.
- A time series has a `source` column (`simulated` or `observed`), and the catchment row is named `catchment`.
- NetCDF and VTU write one variable with a layer dimension. Opening a NetCDF in QGIS needs `layer=` on the export.
- With `parallel` above 1, trials of a HydroModPy search run in worker processes that last, not in threads. A script that calibrates this way needs the `if __name__ == "__main__":` guard. A `metric_fn` must be defined at the top level of a module.
- `[solver.modflow6.runtime] mf6_api_timeout_s` now limits one whole trial of a parallel search. The default is 14400 s, so a longer trial now ends `crashed`.
- With `parallel` above 1, grid, Latin hypercube and random searches feed one queue of workers, and the progress bar moves as each trial ends. `multistart` restarts run side by side. `linearized` derivatives run in workers.
- `scipy_de` accepts `parallel` above 1 and scores a whole generation at once. Optuna `tpe` counts trials in flight as the worst cost so far. At `parallel = 1` nothing changes.
- Calibration refuses old keys of `[calibration]` and names the new one, for example `scoring_window`, `max_iter`, `tolerance` and `roptim_max`.
- Changing the validation window starts a new cache scope and session. A file without the key keeps its cache keys.
- `Project.calibrate()` names its case like `hmp calibrate` (`[simulation] name`, else the project file stem), so both share one session and `resume` finds it. A call with phases writes `sessions/<case>.toml`, overwritten by the next call.
- The preflight refuses a minimiser on one parameter scored on two network bounds of positive weights. It also refuses a steady network-only search that moves K and the recharge factor, and `factor` beside `[flow.sinks_sources.recharge.soil]`.
- The preflight warns when `distance_gap` enters a cost beside another parameter or metric, and when two roots lie more than half a decade apart. Bisection needs every block to publish a signed residual.
- A raw residual cost in a unit, such as an RMSE in m3/s, beside pure-number costs is refused unless `normalize_cost = true`. `sampling = "normal"` is refused by the Optuna engine.
- A run stores the series at each observed station under the station id. A gauge the mesh cannot place is listed as unscored with a warning. `hmp.read(run, "head")` or a lake stage with several stations needs `station=`.
- `hmp run` ends a calibration with the same lines as `hmp calibrate`, which now prints units. `hmp calibrate --dry-run` shows the widest `parallel` of the phases.
- A `[sites]` campaign that holds a calibration can run up to 8 solves side by side without `--force`, up from 2.
- Several modules of `hydromodpy.core`, `project` and `workflow` moved to the layer that uses them. A plugin that imports one of them from its old path must follow it. The public names of `hydromodpy.__all__` do not move.
- Example 04 `run_calibration_api_daily.toml` calibrates on 2016-2018 and validates on 2019-2020. The composite example scores its network block on `distance_mean`.
- The layer matrix of `tests/unit/architecture` no longer grants 20 import edges that no code uses, nor the `calibration -> display` tolerance. Its rows go from the lowest layer to the highest, and a test keeps them so.
- Contributors: fourteen scripts of `tools/` that nothing called, five of them broken, left the repository. Script coverage runs through one wrapper, `tools/ci/coverage_runner.py`, and now measures the examples package. The contributor docs name one environment, `hydromodpy-dev`.
- Contributors: the data tests live in `tests/unit/data/`, laid out like the package, and `tests/unit/data_managers/` is gone. The SIM2 grid configs share one base and the lake chronicle configs another, with the `[data]` schema unchanged. `attach_read_only` lives once, in `hydromodpy.core.io.db_retry`.
- The calibration session report draws the best run with the registered figures, lake level included, and names each image after its figure, for example `hydrograph_sim_obs.png` instead of `best_obs_vs_sim.png`.
- The `reporting` layer is gone. The campaign summary is `hydromodpy.results.export.campaign_summary`, and `hydromodpy.analysis.comparison.compare` is now `hydromodpy.project.compare`.
- `hydromodpy.schema.config_schema` replaces `hydromodpy.config.schema_export` and `hydromodpy.schema.export`. The plan of a `[sites]` project moved to `hydromodpy.project.launch.plan`, the check behind `hmp check` to `hydromodpy.project.api.check`, the resolution of a `[site]` to `hydromodpy.data.sites.single_site`, `MetricsConfig` to `hydromodpy.results.metric_rule` and `PublicationConfig` to `hydromodpy.results.publication`. No row of the layer matrix cites a row below it any more.
- Contributors: `-q`, `-v` and `--debug` set the console level once in `cli/main.py`, so a new command no longer calls `apply_verbosity`.
- Contributors: one registry, `hydromodpy.core.plugin_registry`, serves the evaluator, forward-model, terrain and mesh engines. `calibration/runners/cli_runner.py` is split into `document.py`, `session_scope.py` and `search.py`.
- The recession cloud and the Brutsaert-Nieber coefficient moved to `hydromodpy.results.derive.recession`, `particle_travel_years` to `hydromodpy.results.run.particles`, and the metric CRS helpers to `hydromodpy.core.io.crs`. `hydromodpy.display.maps.geo` is a single module, and `GeoFigureMixin` is gone. Figures draw the same pixels.
- The drain conductance helper that every solver shares is in `hydromodpy.solver.base`, and the Boussinesq catalogs are in `boussinesq/catalog.py`. The MODFLOW 6 build runs as named steps, its solver options live in `modflow6/builders/solver_options.py`, the LAK builder is split in several modules and `modflow6.builders` no longer re-exports names. No input file and no result changes.
- Contributors: `hmp_log_records` is a fixture of `tests/conftest.py`, and `tests/_helpers/transport_guard.py` and `tests/validation/helpers/petsc.py` hold helpers that several test folders used to copy.
- `Catalog.read_geographic_feature`, `list_geographic_features` and `read_geographic_metadata` read the run directory instead of the index, and `Catalog.query_timeseries`, `query_budget` and `query_mass_balance` read through the run. `SimulationZarr` binds the writes and reads of the store as its methods. `record_derived_file` moved to `hydromodpy.results.ledger`. Run files are unchanged.
- `Catalog.load_dataset` builds its cohort with `Catalog.find` and shares the parameter pivot and the field stack of `RunSet`, and returns the same dataset. `DatasetLoader` is replaced by `hydromodpy.results.catalog.dataset_loader.load_dataset`.
- The version is 2.0.0, set in `pyproject.toml`, `CITATION.cff` and `hydromodpy/core/version.py`.
- A key or a table that only a pre-release wrote is refused, and the message names every such key the file holds. The one that still loads is `type` in `[[simulation.process]]`, with a warning, and `hmp doctor --fix-config` writes `kind`. The rule of two minor versions holds for a TOML key or table changed from 2.0.0 on. A name of Python, an `hmp` command or a flag that left in 2.0.0 or earlier has no alias and is refused with a message that names its new form. The alias with a `FutureWarning` holds for a change from 2.2.0 on. The warning of an old form no longer states a delay.
- The two irregular-mesh runs of example 06 (`run_selune_mf6_irregular.toml` and `run_vire_mf6_irregular.toml`) use the current keys. They resolve to the same configuration.
- The documentation site has five doors: User guide, Reference, Theory, Contribute and About. The user guide holds the pages of Get started, How-to and Understand in three parts, the glossary is in the reference, and the old addresses redirect.
- The contributor pages no longer copy what the code or a generated page states. The package pages, the recipes and the storage layout are shorter, and eight engine notes under `docs/source/contribute/architecture/engines/` replace twenty-two pages.
- The development notes of the alphas are `docs/changes-during-the-alphas.md`. They are no longer a page of the site.

### Removed

- Example 04 ships `project.toml`, `py1_run_and_plot.py` and its README, as in version 1. Its six step files, its five calibration files and `run_daily.toml` are gone, and so are the staircase pages of Get started. One page, Example 04, walks through the file and the script, and the calibration guide uses the file of example 10.
- The 70 figure classes of `hydromodpy.display.figures` and the modules that served them: `hydromodpy.display.figure`, `figure_registry`, `figure_table`, `figure_options`, `style`, `maps`, `png_metadata` and `hydromodpy.core.units.labels`. A figure is a request (`hydromodpy.display.request`) drawn by `hydromodpy.display.render`, and `hmp config figures` lists what can be asked. The page `reference/figures` redirects to `reference/figure-requests`.
- `Run.figure_data`, `RunSet.figure_data` and `Session.figure_data`, added earlier in this version. Write `figure(..., data=True)`.
- The keys and values that only a pre-release of 2.0 wrote no longer load. A file or a sealed run that holds one is refused with every such key it holds, each with its current name, and this version does not rewrite the file. The 175 forms are listed in `hydromodpy/config/prerelease_forms.txt`, which leaves in 2.2.0.
- `model_legacy_keys` and `model_retired_keys` of `HydroModelBase`, `CALIBRATION_RENAMES` of `hydromodpy.calibration.config`, `OLD_PROPERTY_IDS` and `NEVER_READ_IDS` of `hydromodpy.model.properties.property_ids`. A key only a pre-release of 2.0 wrote is refused, with its current name.
- `hydromodpy.model.transport.transport.Transport` and the `transport` member of the run setup. The transport solvers read their table directly.
- geographic.catchment.dem_init_path. Declare the DEM as [[data.dem.sources]] with source = "file". A file that still writes it is refused, `hmp doctor --fix-config` writes the `[[data.dem.sources]]` row, and a sealed run config still reads it.
- hmp data check and hydromodpy.data.workspace.custom_scan.
- hydromodpy.core.io.http_client and hydromodpy.core.io.pinned_download. Use hydromodpy.core.io.fetch.
- PyHELP, the Picard solver of Boussinesq, the TIFF maps of MODFLOW-NWT, the MODPATH post-processing and the job
  chain moved to `hydromodpy_annex/`, which is not in the wheel. `ModflowNwt.post_processing`,
  `Modpath.post_processing` and `Modpath.filt_processing` are gone; call `run_post_processing`, `write_shapefiles` and
  `filter_pathlines` of the annex. `hydromodpy.physics.hydrology.pyhelp` and the chain names of `hydromodpy.schema.job`
  are gone.
- `hmp dev manage` is gone. It is refused with `python -m hydromodpy_server --root ROOT`, the HTTP server of the repository.
- `is_boundary_condition_active` and `active_side_dirichlet_boundary_ids` of
  `hydromodpy.model.boundaries.boundary_condition_registry` are gone. A backend reads `Model.boundaries`.
- The solver functions `get_solver_adapter`, `get_extractor`, `get_extractor_instance`, `capabilities`,
  `accepted_meshes`, `list_pairs`, `list_extractor_pairs`, `pairs_for_process`, `required_bindings`, `is_supported`,
  `is_adapter`, `known_process_types`, `register_extractor` and `load_extractor_plugins` of
  `hydromodpy.solver.base.registry`, and `MeshReadingAdapter` and `missing_adapter_members` of
  `hydromodpy.solver.base.adapter_protocol`, are gone. Use `hydromodpy.solver.base.registry.solvers` and `extractors`.
- `hydromodpy.core.contracts.solver_registry` is gone. The callers read `hydromodpy.solver.base.registry` directly.
- `missing_class_members` of `hydromodpy.data.source.port` is gone. `data_sources.register()` refuses a class
  member that is absent or `None`.
- `builtin_ids`, `list_ids`, `is_registered` and `resolve_id` of `PluginRegistry` are gone, with the module functions
  `list_source_ids`, `builtin_source_ids`, `list_engine_ids`, `builtin_engine_ids`, `list_evaluator_ids`,
  `builtin_evaluator_ids`, `list_model_ids`, `builtin_model_ids`, `is_registered`, `resolve_id` and
  `resolved_engine_id`. Use `names()`, `names(shipped_only=True)`, `x in names()` and `get(x).<id attribute>`.
- `RESTART_CAPABILITY` and `CYCLIC_SPINUP_CAPABILITY` of `hydromodpy.config.hydromodpy_config` and
  `SURFACE_EXCESS_CAPABILITY` of `hydromodpy.workflow.steps.planning` are gone with the capability names they held.
- `Modflow6Backend`, `ModflowNwtBackend`, `BoussinesqBackend`, `CustomBackend`, `SolverBackendConfig`,
  `BUILTIN_BACKENDS`, `backend_for_solver`, `solver_name_of_backend` and `SolverConfig.validate_registry` of
  `hydromodpy.solver.base.solver_config`; the `runtime` field of `FlowConfig`; `validate_registry` of the process
  models of `hydromodpy.solver.base.simulation_config`.
- The columns `supported_backends` and `backend_packages` of `FlowBoundaryDefinition`,
  `supported_boundary_ids_for_backend` and `FlowBoundaryBackend` of
  `hydromodpy.model.boundaries.boundary_condition_registry`, and `layering_refusal` of
  `hydromodpy.solver.boussinesq.solver_contract`. A solver says what it builds through its `supports`.
  `BoundaryConditionBundle.unsupported_active_ids(backend)` is now `active_ids_outside(supports)`.
- `RunResult`, `STOP_BEFORE_THE_SOLVE`, `post_run_results`, `resolve_run_model_name`, `resolve_base_model_name` and
  `flow_model_name`, and the re-exports of `hydromodpy.solver`, `hydromodpy.solver.base` and
  `hydromodpy.solver.modflow6.adapters`. The run name is chosen once by the runner.
- `PRIVATE_TRIAL_RECHARGE_KEY` and `TRIAL_RECHARGE_DIRNAME` of `hydromodpy.solver.modflow6.builders.recharge`. The
  calibration sandbox names the forcing folder of a trial.
- `hydromodpy.results.run.rerun_contract` and `ProjectRerunProvider` of `hydromodpy.project.dispatch.rerun`.
- `resolve_mesh_bundle` of `hydromodpy.solver.boussinesq.flow_to_boussinesq_adapter`, the mesh summary key
  `output_exchange_bundle_dir` and `SetupContext.mesh_bundle`. A mesh bundle comes from the `exchange_mesh` option.
- `hydromodpy.catchment.delineation.registry` (`get_backend`, `register_backend`,
  `available_backends`, `clear_backend_cache`) and the `kind` argument of
  `get_whitebox_backend`. `get_whitebox_backend()` returns the one Whitebox environment of the
  process, and a caller passes another backend by argument.
- `get_whitebox_backend` and `clear_whitebox_backend_cache` of
  `hydromodpy.catchment.delineation.whitebox_workflows_backend`.
- `last_largest_drainable_share`, a module value written during a run. `upstream_area` returns
  the value.
- The `SOURCES` tables, `SourceContext`, and the legacy helper factories (`sim2_source`,
  `explore2_source`) of the variable managers across precipitation, etp, temperature, wind,
  humidity, radiation, soil_moisture, runoff, recharge, and oceanic are gone.
- `hydromodpy.data.source` no longer re-exports names. Import each name from the module that
  defines it.
- `hydromodpy.data.source.registry.get_serving` is gone. A source is registered under the
  section that asks for it, so a class of another payload kind cannot be named by that section
  any more; the two hydrography seams that still check the kind read the declaration of the
  class they resolved.
- STAC and the standalone PROV view leave the wheel for `hydromodpy_annex`. `format = "stac"`
  and `"prov"` are refused unless `hydromodpy_annex` can be imported. RO-Crate stays, with its
  PROV activities.
- `hydromodpy.results.export` no longer re-exports names. Import each name from the module that
  defines it.
- `FigureSpec.required_solvers` and the `required_solvers` column of `hmp viz list` are gone.
  No figure set them.
- `hydromodpy.display` no longer re-exports names. Import each name from the module that
  defines it.
- `hydromodpy.bootstrap` and the providers it installed. The library needs no start-up call, and
  a calibration fills its own trial pipeline, in each worker process too.
- `register_optimizer`, `available_optimizers` and `typed_methods`. Use `optimizers.names()` and
  an entry point or an in-tree path.
- `Catalog.from_toml`, `Catalog.from_json` and `Catalog.from_dict`. Use `hmp.open` on the
  project, or `Catalog.from_workspace(HydroModPyConfig.from_toml(path).workspace)`.
- `GeologyField.from_dict` and `GeologyField.from_toml` of
  `hydromodpy.model.properties.geology_field` are gone. Build a field on its own with
  `geology_field_from_config` and `geology_field_from_toml` of
  `hydromodpy.data.variables.geology.io`.
- `hydromodpy.catchment.protocols`, which registered the geology data source, is gone.
  `geology_lines` of `hydromodpy/mesh/planning` takes `read_vector`, the reader of one vector
  geology map, as an argument passed by the caller.

- `[calibration].forward_model` and the `ForwardModel` port are removed. A global model is a solver backend: name it by `solver.backend` and calibrate it with the pipeline evaluator.
- The solver aliases mf6 and nwt of `hmp catalog ls --solver` are gone. Write the full backend name.
- `hydromodpy.schema.validate_field` and `hydromodpy.schema.ValidationResult`: `check(document, partial=True)` replaces them. `hydromodpy.schema` re-exports nothing, so `export_full_schema`, `build_config_meta` and `build_field_validators` are imported from `hydromodpy.schema.config_schema`.
- `hydromodpy.config.export_checks`: its two checks are rows of `CROSS_RULES` in `hydromodpy.config.cross_checks`. `require_site_for_real_catchment` and `REAL_CATCHMENT_DEFINITIONS` moved there from `hydromodpy.config.hydromodpy_config`.
- `hmp config validate-field`, which had no handler. Use `hmp check FILE --partial`, or `hmp.check` from Python.
- `hydromodpy.project.check` (`check_project`, `CheckReport`), replaced by `hydromodpy.project.api.check`, which returns a list of `Diagnostic`.
- The data cache database `data/cache.duckdb` and `hydromodpy.data.registry`. The sidecar next to each fetched file is the cache entry. A data folder that still holds a `cache.duckdb` of a pre-release is refused with a sentence that names `hmp workspace clean --data-cache`.
- The private data cache of each case of a `[sites]` launch. A case writes its files and their sidecars in the shared data folder, one station at a time under a file lock.
- `hmp data add`. A user file goes under `inputs/` and is named by a `source = "file"` block, and an ASC raster is converted when it is read. `hydromodpy.data.ingest.convert_timeseries_csv_to_parquet` and `hydromodpy.data.request.cache_verbs.add_data_entry` leave with it.
- `hydromodpy.project.lock`. Its verbs are `lock_data`, `verify_data_lock` and `prune_data` in `hydromodpy.project.data_cache`, and `hydromodpy.data.request.cache_verbs.prune_data_cache` leaves for `prune_data`.
- `HMP_AUTO_MIGRATE` and `HMP_DATA_CACHE_PRIVATE`.
- `hydromodpy.core.contracts.data_cache_backend`, `DATA_CACHE_FILENAME`, `RUN_DATA_CACHE_FILENAME` and `data_cache_path_for` of `hydromodpy.core.state.layout`, and `CACHE_INDEX` of `hydromodpy.schema.sources`. The data cache has no database.
- The temporary `.hmp_effective_*.toml` copy that `--set` and `--overlay` wrote beside the file, and `hydromodpy.cli.effective_toml`, whose parts live in `hydromodpy.config.loading`.
- `run_dirname`, `MAX_DIRNAME_LEN` and `RunNameTooLongError`, replaced by `check_name` and `MAX_NAME_LENGTH` of `hydromodpy.core.state.names`.
- `[geographic] reuse_existing_outputs` and `[geographic] reg_fold`. A file that writes them is refused with the replacement to write, and a sealed config drops them in silence.
- `hydromodpy.results.geographic_cache`, which nothing called.
- `hydromodpy.catchment.preprocess.regional_flow_job`, which nothing called once `reg_fold` left. To share a conditioned DEM between projects, declare `state = "conditioned"` on its `[data.dem.sources]` entry.
- `HANDOFF_PRODUCTS` of `hydromodpy.solver.base.adapter_protocol`; `face_flow` is a name of the field registry.
- `hydromodpy.results.fit_metrics`. Its functions are in `hydromodpy.results.score`.
- The `LANGUAGES` constant of `hydromodpy.config.check`. The languages are `LANGS` in `hydromodpy.schema.phrases`.
- The lineage kind `published`: a copy has no seal of its own and names its source in `PUBLICATION.json`.
- `hydromodpy.results.derive.views.catchment_total`. Use `budget_over(run, term)`.
- The field `storage_change`, which no solver wrote. Read the storage with `budget_over(run, "storage")`.
- `figures/`, `exports/` and `report/` from the artifact list of `manifest.json`, and the figure asset of the STAC view of a run.
- The `session_id` option of the calibration figures (a `Session` is one session), the figure options `SessionId` and `TrialsSessionId`, and the objective series that `calibration_convergence` read from the station `_calibration`.
- The report TOML of `hmp report catchment` and the flags `--run-overview`, `--run-simulation`, `--context-only`, `--report-only`, `--stream-run-logs` and `--strict-figure-postflight`, with their `--no-` forms. Write `hmp run`, then `hmp report catchment RUN`. The preset `generic` is refused.
- `SessionReportData` and `load_session_report_data` of `hydromodpy.calibration.report`, `step_render_calibration_report`, and `CATCHMENT_PRESETS` of `hydromodpy.cli.commands.report`. The summary of a session is `hydromodpy.results.session.summary`, its report `hydromodpy.project.report.report_session`.
- The modules `hydromodpy.display.report_blocks`, `hydromodpy.display.catchment_report`, `hydromodpy.display.calibration_report`, `hydromodpy.display.overview.web` and `hydromodpy.workflow.steps.calibration`. The report engine is `hydromodpy.display.report` (`engine`, `pages`, `presets`) and its caller `hydromodpy.project.report`. An import of an old path is refused with the new one.
- The variable `HMP_OVERVIEW_HTML_REVIEW_LEVELS`. The review pages of a data overview are always written.
- `hmp.figure`, `hmp.report`, `hmp.calibration_phases`, `hmp.compare_pair`, `hmp.example_add`, `hmp.example_list`, `hmp.example_show` and `hmp.Workspace`. Each is refused with the call that replaces it. `hmp.read`, `hmp.index` and `hmp.Catalog` stay at the top level beside the fifteen verbs, because the runs of a pre-release are read through them.
- `AmbiguousReferenceError`, `SimulationNotFoundError`, `CatalogError`, `RunNotSealedError`, `FieldNotFoundError`, `ComparisonCaseError` and `ComparisonReferenceError` at the top level. Each is refused with the module that defines it, where it stays.
- `hydromodpy.results.catalog.facade.compare_pair`, use `compare([a, b]).table`.
- The `HMP_RUN_SCRATCH` environment variable. The scratch folder of a run lives in a context variable and a calibration worker receives it in its payload.
- `forget_old_forms_told` and the memory of the old forms already told are gone from `hydromodpy.core.config_kit.base`. The old form of a key is a `ConfigKeyRenamedWarning` shown once per file and key by the default filter of Python, so a script that wants to see it again sets the filter to `always`.
- The lazy attribute access of the packages listed under Changed: `import hydromodpy.core; hydromodpy.core.WorkflowContext` and the like no longer resolve.
- The static completion scripts of `hmp completion bash`, `zsh` and `fish`, and the option `hmp completion --argcomplete` (refused, with `hmp completion SHELL`).
- Eleven functions that nothing called: `bbox_contains`, `filter_locations_by_bbox` and `nearest_location` of `hydromodpy.data.common.geometry`, `parse_loc_filename` and `write_parquet` of `hydromodpy.data.common.files`, `get_conversion_factor` of `hydromodpy.data.common.units`, `check_required_columns` of `hydromodpy.data.contracts.completeness`, `iter_chronicle_files` of `hydromodpy.data.ingest.tables`, `parse_atom_entries` of `hydromodpy.data.variables.dem.apis.geoplateforme_download`, `default_geology_data_source` of `hydromodpy.data.variables.geology.io` and `build_zone_class_index_on_dataframe` of `hydromodpy.data.variables.geology.processing`.
- Names no code, no example and no document reads, with their tests: `flow_products_from_paths`, `build_river_mesh_trace_from_vector`, `DEM_correcflow_analysis`, `flow_persistence`, `traits_of`, `is_valid_field_metadata`, `load_field_param_toml`, `reproject_coord`, `reproject_shp`, `mask_by_dem`, `reproject_tif`, `from_workspace_relative`, `is_under_workspace`, `to_workspace_uri`, `observable_time_method`, `plot_lake_abacus_comparison`, `rasterize_points`, `make_piecewise_constant_daily_qin`, `normalize_initial_condition_payload`, `normalize_boundary_condition_payload`, `normalize_sink_source_payload`, `elapsed_seconds_for_time_keys`, `step_end_elapsed_seconds_from_payload`, `list_rows`, `config_option_for`, `missing_field_options`, `release_flux_network_overlap_metrics`, `release_flux_network_distance_metrics`, `resolve_source_runs`, `verify_fingerprint`, `python_value_type`, `write_schemas`, `sources_by_publisher`, `solve_backward_euler_step`, `solve_steady_state`, `dsmooth_positive_thickness_dh`, `smooth_clip_01`, `resolve_surface_interaction_model`, `rate_of`, the MODFLOW 6 `ensure_solver_routing_context`, `boundary_start_value`, `lake_definitions_for_bedleak`, `managed_bin_dir`, `resolve_run_output`, `topological_cohorts` and `restore_seepage_raster_from_store`. The unused methods `set_parameters_from_config` and `set_initial_conditions` of `ProcessSpatial` go with it.
- The Windows-only hashing of long vector layer names and of MODFLOW 6 output names. `hydromodpy.results.zarr_store.zarr_schema.windows_long_path` is gone, use `hydromodpy.core.io.filesystem.native_io_path`, and `WINDOWS_SOLVER_PATH_LIMIT` is gone, use `hydromodpy.core.io.filesystem.WINDOWS_PATH_LIMIT` (no alias). `death_is_proven` was born in 4.20 in `hydromodpy.core.state.host`, so it takes no line.
- The French meeting notes under `docs/_dev_notes/AquiFR_integration/` and the old class diagram `docs/class_diagrams/architecture_condensee_corrigee.png` left the repository.
- `catchment_mismatch` as it was. The old number is now called `basin_mismatch`.
- A network output can no longer score against `geographic.river_network`, because the DEM-derived network is no observation. `hmp doctor --fix-config` says to write `map.complete = "data.hydrography"` or a vector file.
- `hydromodpy.core.Workspace`, which never resolved. Use `Workspace` from `hydromodpy.project.accessors`. `hydromodpy.core.io.crs.haversine_km` is gone, use `hydromodpy.data.common.geometry.haversine_km`.
- The B0 network and transient case left the package for `validation_cases/calibration/network_transient_b0/`.
- Helpers that nothing called: the re-export modules at the root of `physics/hydrology/pyhelp/`, `apply_simulation_time_to_flow_wells`, `apply_simulation_time_to_flow_boundary_conditions`, `SimulationPlan.is_empty` and the `Transport.update_*_parameters` helpers.
- Modules that nothing called: `modflow_common/recharge_evt_routing.py`, `boussinesq/assembly/residual_facade.py` and `boussinesq/forcing_resolution.py`.
- The unused `balanced` option and the `streambed_top` and `streambed_connection` arguments of `write_mesh`.
- The docs no longer use PlantUML, sphinx-polyversion, doc8 and sphinx-lint, which leave the `docs` extra. A diagram is a `graphviz` block, and `make -C docs clean` also empties the generated source folders.
- `hmp show --lang` and the `lang` argument of `hydromodpy.show`. The report is written in English, and the sheet of `--preset management` goes to `report/sheet/index.html` instead of `report/sheet-en` and `report/sheet-fr`.

### Fixed

- The `water_budget` figure stacks `constant_head` alone. It also stacked `constant_head_stream`, a part of it, so the stream-role constant head was counted twice. The monthly climatology of the overview reads `Mean daily rate (mm/d)`, since it draws the monthly mean of a daily forcing, and the report prints the outlet coordinates to the metre instead of `3.485e+05`.
- A staged calibration passes the value an earlier phase froze, such as K, to every trial of the later phase. When that phase sampled profiles only, such as Sy, its trials and a run promoted from a kept solve solved at the value of the file. Run such a calibration again: its later phases, and the runs it promoted, change.
- A section that crosses inactive cells, such as the nodata border of a DEM taken whole as the domain, leaves them out. It drew their sentinel base of -9999 m in the frame and in the label.
- A map leaves the inactive cells of a domain blank. A DEM with a nodata border drew them at -9999 m and stretched the colour bar of the relief down to it.
- A GeoTIFF exported into another CRS reads `resolution` in the units of that CRS. `resolution = 0.0005` with `crs = "EPSG:4326"` asked for 23 million pixels a side and the export failed.
- An export that fails after the seal no longer stops the figures. They are drawn, then the run exits with the export error.
- `engine = ["static", "interactive"]` writes the PNG and the HTML page during a run, where it wrote the PNG alone. A series of one period is skipped with its reason, where it drew an empty panel, and `hmp show <run> --figure <name> --time <date>` draws that date.
- `hmp run --dry-run` of a calibration file checks it as `hmp calibrate --dry-run` does, where it failed with HMPY.E600. `hmp calibrate --dry-run --overlay` checks the whole changed document, so a parameter the overlay calibrates is found.
- A run name that matches several versions says to name one by its directory, `runs/<name>`.
- `hmp doctor` warns on an index of another schema and on runs sealed by a version it does not read, where it stopped with an error.
- `session.trials` has one column per searched parameter, and `project.runs` prints the completed runs with their label and NSE.
- HydroModPy imports again on Python 3.11. Five frozen dataclasses took a read-only mapping as their default, which Python 3.11 refuses at import, so every `hmp` command stopped there.
- Two workers that start one fresh case at the same instant no longer write two folders. The second could find no folder, then see the one the first had just made, and take `<case>_v2`. It is now refused as claimed.
- `Run completed: <run> [id] <time>` counts the time up to the line, the exports and the figures included. It gave the time up to the seal, so a promoted run that took its solve from its trial read 2 s under a promotion of 27 s. `hmp show` still gives the time up to the seal.
- A figure or an export the run cannot make is named before the solve, by `hmp check` and `hmp run`: a field no solver of the run writes (a concentration with no transport, the particles with no tracking), a layer past the last one of the model, and a figure of a calibration session in a file that calibrates nothing. After the solve the run skips each of them with a warning. An export of a name the run holds none of failed the whole step after the seal and left the figures undrawn, and a figure that did not apply went out with no word.
- `special` written in a `[[display.figure]]` table is refused with the `preset` to write. `hmp check` passed it and `hmp run` then found a figure with nothing to draw.
- A calibration with `parallel` above 1 keeps its progress bar in one place. Each worker process wrote its warnings on the terminal itself, which cut the bar and printed it again under each line, once per worker. A worker now hands what it would print to the parent, which prints each warning once above the bar. A promotion of one run no longer shows a `Promoting calibrated runs` bar that stayed at 0/1, only the line of the run and its time.
- The console says when a calibration writes its calibrated run, `Writing run <name> from trial <n>`, with its duration once done, and the files of the `[[export]]` blocks have their own `exports` line after `seal`. The promotion wrote its seal, its exports and its figures without a line, which read as a long seal and as exports written before the run was done. The order stays seal, exports, figures, since the exports and the figures read the sealed run.
- A map with classes, such as `network_agreement`, draws in 4 s instead of 146 s on the 54,000 cells of the Nançon at 75 m. Its legend took matplotlib's `best` place, found by testing every cell, and now takes the corner of the map with the fewest cells. The maps of the particle tracks do the same. A calibration drew this figure for its promoted run.
- On a project with a lake, a second `Project.simulate(set=...)`, `hmp.run(set=...)` or `lab.set` no longer fails on the data types the lake added (`lake_inflow`). A change keeps in `data.types` the types that have a section, as the seal does.
- A second `Project.simulate` whose `set` moves a section the catchment, the data or the mesh are built from builds them again, where it reused those of the run before and sealed them under the new configuration. On example 00, `set={"geographic.catchment.buff_area": "30% of sqrt(area)"}` after a first run now seals the 1 548 cells of the same run made in one go, not 980. A moved `simulation.time` also lays out the time grid again.
- A change that switches a lake, a cutoff wall or a flow barrier on or off, or moves its line, now builds the mesh again, in a second `Project.simulate` and in the lab. Such a run kept the mesh of the run before: on the island of the tests a lake switched on sealed 130 cells, not the 477 of the same run made in one go.
- A run played in windows by `hmp.run(file, until_step=...)` no longer solves again at each call. The geographic step now names the terrain it stored in the product cache, which outlives the project, where it named the scratch tree that closing the project deletes.
- `hmp run FILE --dry-run` refuses a file that `hmp check` refuses, with exit code 14, where it printed a plan and exited 0. `hmp catalog trash NAME` moves the run it announces when a session carries the same name, where it moved the session. `hmp stop` takes the directory of a run or a session. Port tests now write every export kind a format declares. READMEs of the ports say what the code does for `regular` cells, the Boussinesq engines, the linear reservoir start, `engine_version` and the evaluator options.
- MODFLOW 6: an explicit SFR reaches table numbered with an outlet before its source no longer fails with a `KeyError`, and a loop of reaches is refused by name. A lake outlet mover to a reach or a lake the build has not made, or `mover.lake` naming its own lake, is refused before MODFLOW 6 runs. A marnage lake column with no active layer is refused where it wrote its bed connection to layer -1.
- An ETP rate given as a numpy array to MODFLOW-NWT no longer fails with a `TypeError`. `simulation.time.step_value = true` is refused, where it was read as one day. The warning about reaches that nothing traces counts a reach cut at both ends once, not twice. A generated river network with no CRS and no `crs_project` now warns that the mesh follows no river.
- A run or a replay started by `hmp run`, by `hydromodpy.run` or by the server works in a scratch folder of its own, `.hmp/scratch/<run>.p<pid>/`, as a run started from a `Project` already did. Two runs of one project at the same time wrote the same `.hmp/scratch/_preprocessing/geographic/` files and one of them could fail on a shapefile the other was writing.
- `tools/ci/removal_proof.py` refuses a set of mutants that mutmut did not finish to write, and waits longer for a larger set. A module with no mutant file was counted as proved at no cost, and a cut generation could leave a mutated module empty, which made every test set that imports it fail at collection. A module whose tests fail with no mutant is now set aside before any mutant is played, in `plan` and in `check`, and `tools/ci/proof.py` reports it as a loss. The plan logs its progress by tenths. A mutant counts as killed only when the kept tests end with a red test that the run names. A timeout, a crash or a run with no named red test proves nothing, and the tests it would have let go are put back. The warm runner flushes the output of each run, which it lost before, so a kill names its test.
- A published run whose document names its data by a relative path such as `../../data/rain.nc` keeps that
  path. The redaction of absolute paths took the `/` after `..` for a root and wrote `..<absolute path>`, so
  `hmp catalog rerun` of the shared copy refused the document.
- A shared run that reads its stations from a user file brings the station row in `INSTALL.toml` again. The row
  was looked up under the provider name `file` while the data file carries `custom`, so the copy failed on a
  missing station.
- `hmp replay` of a published copy that was killed once no longer makes every later replay of that copy fail with
  `FileExistsError`. The folder it left in `.hmp/replay/` is removed once its process is gone, and a second replay of
  the same copy into the same project while the first one runs is refused with a write conflict.
- A local delivery whose destination file is a symbolic link replaces the link again, as before, and no longer the
  file it points to.
- On Linux and macOS a `PermissionError` on a lock file, a launcher lease or a folder rename is raised at once again, as before. Only Windows tries again, for up to 310 ms.
- A lock file put back by a copy, on a volume without hard links, stays with its holder, which can still renew and
  release it. A lock file now carries a `token` drawn at each take.
- A file linked or copied by `link_or_copy` keeps the dates of its source when it is copied, as `shutil.copy2` did.
- The temporary folder of a product written on a host whose name holds dots is swept once its writer is dead, and no
  longer only after a day.
- On Windows, a JSON document or the project index published while a reader holds the old file is tried again for up
  to 310 ms before the error is raised.
- A run with `zone_partic = "seepage_clip"` stopped with a KeyError since the outputs of the solver are extracted after every run. MODPATH now builds the seepage raster from the heads of its flow run, with the seepage rule of the run store, and finds those heads under the NWT name of a run whose name holds spaces.
- Hub'Eau clients report dropped stations via report_dropped instead of silently ignoring empty chronicles.
- Hub'Eau product QIXM discharge conversion (l/s to m3/s).
- The steady start of a transient Boussinesq run with the `petsc` backend and `ts_vi_obstacle` used to stop with `AttributeError`. It runs again, with `regularized_partition` for the auxiliary solve, as in 2.0.0a5.
- A `flow.restart_from` given as a run name or a sim_id is now read on a resume and in a calibration trial, as it is on
  a first run. Before, only a path worked there.
- The frozen config of a run whose catchment reads its DEM from `[[data.dem.sources]]` validates again.
- MODPATH and MT3DMS build their deck again, and the `seepage_clip` release raster reads the water table cell by cell.
- `hmp run --frozen` replays a station that answered nothing. `hydromodpy.lock` pins it as an input with `empty = true` and no sha256, and an empty answer the lockfile does not pin is refused. Before, every such station was refused, because the lockfile could not pin it.
- The root search of a calibration keeps one cost per point of its search variable, so a point that failed and was solved when asked again no longer breaks the interval around the root.
- The catchment series and the calibration discharge keep no module state between runs. A reused id of an earlier context no longer silenced the runoff warning of a new one.
- The matching card names the unit of a parameter from the session journal first, so `K (m/s)` instead of `K (-)`.
- Two runs in two threads of one process write each its own run.log, keep each its own scratch folder, and no run saves or restores the warning filters of the process.
- A figure render no longer switches the matplotlib backend or leaves a style in rcParams, so two renders in two threads of one process draw each its own style; figures are drawn without pyplot, which is kept only for quicklook.
- `hmp check` no longer crashes on a `[flow.param.<id>]` table that has no `[flow.param.<id>.field]` section. The model refuses it as a value error with the same sentence, so `check` reports it like any other refusal.
- `hydrograph_sim_obs`, `scatter_one_to_one`, `recession_power_law` and `residuals` raise `FigureNotApplicable` when the run holds no observation, no shared timestamp or no falling limb, so a run with `on_error = "raise"` skips them with the reason instead of stopping.
- `calibration_landscape`, `calibration_pairplot` and `calibration_objective_surface` raise `FigureNotApplicable` when the session sampled too few parameters, too few finite trials or collinear trials. A malformed `parameters=` argument is still a `ValueError`.
- `simulated_active_network_reference_overlay` reports a run without a reference hydrographic network as unavailable instead of raising `KeyError`.
- On Windows, promoting a kept trial and importing a published run no longer fail on the reserved folder, and a calibration worker ends together with the solver it started.
- `hmp replay` no longer refuses with HMPY.E210 a run that read station files from a user folder (hydrometry,
  piezometry, intermittency, and the grid families read from a CSV folder). The run now pins the location file
  beside each series in `inputs.json`. A run stored before this fix stays refused, and the refusal names the
  remedy: `hmp data lock` for a pin of `hydromodpy.lock`, a new `hmp run` for a pin of `inputs.json`.
- The validation launcher makes the `path_file` of a forcing series absolute, as it does for `path` and `*_path`, so the tide and the two linearized transient cases find their forcing CSV from the output folder.
- A project whose DEM comes from a `[data.dem]` source alone, with no `dem_init_path`, opens again.
- The MODFLOW 6 `discharge` of a run with a lake and no SFR, the Boussinesq `discharge` and the Boussinesq budget terms. Sizes are in Numbers.
- A network output whose `time` falls on a stamp, and a window that ends on a stamp, now read the right period.
- The soil reservoir citations are checked against the sources. The description of `curve_number` no longer claims an explanation that no source supports.
- `load_to_numpy` reports a GeoTIFF without a CRS instead of raising `AttributeError`. `load_to_xarray` labels the real axes after a reprojection to degrees.
- `select_within_polygon_points` now filters the grid. PyHELP ERA5 preprocessing with `nearest_filter=False` receives only the points inside the polygon.
- Unit types such as `LengthMeters` give a pydantic `ValidationError` for a boolean, a list or a table without `value`. A TOML error in a later `[[table]]` block points at that block.
- `Project.calibrate()` refuses `method`, `max_trials`, `save_runs`, `seed`, `outputs`, `objective_blocks` and `phases` when the calibration comes from a file. `resume=True` works on the programmatic routes.
- `Project.calibrate` without phases honours `uncertainty.method = "linearized"` and returns `parameter_uncertainty`. A phased calibration from a project in memory no longer fails when a phase overrides the regime.
- `hmp doctor --fix-config` reads inherited files for the timestep, `start_datetime` and `[site] gauge`. It keeps the weights of each map and refuses dotted-key network outputs with a clear message.
- A sealed run config with `roptim_max` other than 2 reads and replays. Two parameters on one path, `path` with `target`, and `mode = "scale"` on a zero value are refused at load.
- A worker that dies marks its trial `crashed` and the search goes on. A stuck `mf6` is killed with its worker. Ctrl-C or SIGTERM at `parallel` above 1 ends the solves at once.
- Warnings say a value reached a bound only when it is on it. A minimiser on one parameter and two bounds is refused only for signed residuals. A calibration that scores different blocks in different phases is accepted.
- The `calibration_progress` figure of a staged calibration shows the value a phase froze, so the best run reads `K = 7.96e-05 m/s` instead of `K = nan`.
- A retired root section such as `[modflow]` is refused by its sentence when a mapping is validated directly, as it already was in a TOML file. `hmp check` no longer lists a `ResourceWarning` among the warnings of a file.
- The Hub'Eau client no longer lists `HmnJ`, a product the API refuses, and the `product` example shows `HIXnJ`.
- An interrupted `hmp run`, `hmp calibrate` or `hmp spinup` prints `Interrupted.` like every other command, still with exit code 130.
- A mesh or terrain engine registered by hand can no longer take the id of a built-in engine that is not imported yet. The calibration preflight writes a window bound with its time when it is not at midnight, like the scoring.
- The parameter cost profile reads search bounds stored as JSON text, like the calibration progress card. The Piper, Schoeller and Stiff diagrams refuse an unreadable source with the same message.
- `import_zarr_field` refuses a field store whose schema version is outside the read window, like every other reader. A NetCDF export refuses a time step outside the axis of a field rebuilt on read instead of wrapping it. The STAC, RO-Crate and PROV views written outside a run directory are written atomically, and a NetCDF export no longer uses a fixed temporary file name.
- `RunSet.to_xarray` warns about a run whose field store cannot be opened instead of skipping it silently. `Catalog.describe`, `variables`, `metrics` and `stations` no longer hide errors other than a missing table or view of the index.
- A bisection search no longer stops with `TypeError` when a cut point whose solve failed is asked again and solves. Intervals from other curves are unchanged.
- `manifest.json` gives the sha256 of `fields.zarr`, and `hmp doctor` reports a field store changed since the seal. A seal written before has none and still reads. The STAC and RO-Crate views give no checksum for the store, because it is a directory and not a file.
- The matching card of a calibration now reads the unit of K from the session journal (`bounds.<name>.units`) before the session config, so its axis no longer shows `K (-)` when the journal says `m/s`.
- `hmp run` ends on `Run completed` and `next:` again, after the figures it draws, as the Get started page says. The figure summary came after them. The Quick start check keeps `HMP_EXAMPLES_SOURCE`, so CI fetches example 04 from the checkout before the tag exists.
- `hmp.calibrate` takes a run request, which it failed on with `'NoneType' object has no attribute 'model_dump'`, and reads its `set`, `phase`, `name`, `resume`, `force` and `dry_run` as the keywords. `PlanDraft.to_dict()` of a plan with no `[sites]` gives no `lines` where it failed with an `AttributeError`, so a `dry_run` of `hmp.run` answers over the HTTP server.
- A date of `[simulation.time]`, of a `steady_window` or of a calibration `window` is a TOML date or an ISO 8601 string. `start_datetime = 2003` and `"2003"` were read as 1970-01-01 00:33:23, and `"01/02/2003"` in a window as 2 January, so all three are refused, and so are two bounds of which only one carries a UTC offset.

### Security

- A call with allowed roots, as the server gives each project, checks every path its document names before a step reads it, and the run `flow.restart_from` names. Before, only the DEM, a file source, an export, a delivery and the `base_config` chain were checked, so a `mask_path` or a `values_table_path` could read a file of another organisation.
- The HTTP server refuses a TOML file whose `base_config` chain leaves the project, before the file outside is read. An uploaded TOML could read the configuration of another organisation through `..` or an absolute `base_config`. `Environment.require_chain` holds the check.
- `Pillow` now starts at 13.0.0, the first version with the 2026 security fixes.

### Numbers

Sizes come from example 04 unless another case is named. Runs of a pre-release are not comparable on these quantities.

<!-- numbers:begin -->
- Hub'Eau product QIXM (monthly maximum instantaneous discharge) was read as a water level in m, with the l/s value unconverted. It is now a discharge in m3/s, 1000 times smaller. QixM, which Hub'Eau does not serve and which returned no observation, is read as QIXM.
- With station_ids and max_stations both set, Hub'Eau hydrometry loaded only the first max_stations named stations that had data and never said so. max_stations now counts only the stations a search over the extent finds, and every named station is loaded.
- Hub'Eau cache looked up cached series without product in the cache key. An entry whose product differed answered anyway.
- A stress-period stamp was compared with the observed value at the stamp instead of the mean of the period it closes, so discharge scores (NSE, KGE, RMSE) of these runs are not comparable with later ones.
- MF6 wells and sides were placed on the triangulation instead of the Voronoi dual cells, MODFLOW-NWT stored one slice per time step and read a wrong budget, and Boussinesq ignored the steady first period, the bed thickness of drains, the recharge rule of fixed-head cells and the sub-steps; fixed between a8323c810 and eb4d34e2a.
- The MODFLOW 6 DISV took the ground as its top, so the top layer had an uneven thickness and heads under a varying thickness were off by 0.16 to 0.31 m on the Nancon; the DISV now carries a computation top, fixed in 5d0d5bb87.
- A run started from flow.restart_from read the last head of the earlier run as stored, rounded to 2^-17 under the compact precision, up to 0.8 mm on 100 m of head. It now reads final_state, in double precision.
- The cyclic spin-up carried the heads from one cycle to the next and restarted every lake from its initial_stage, so the lake never settled. Each cycle now starts from the final stage of the previous one.
- The percent_error of the water mass_balance of a stamp that closes one time step was copied from the PERCENT DISCREPANCY column of the listing, which MODFLOW prints to 0.01 %. It is now recomputed from IN - OUT and the totals, as for a stamp of several steps. On example 05 (Gouville, 366 daily steps) 365 steps read 0.00, they now read a median of 3.2e-4 %, and the largest stays 0.13 %.
- MODFLOW 6 GWT saved the concentration at every time step, so a run with sub-steps stored more slices than periods and slice k of the concentration was not period k. It now saves the last step of each period, as the head. On example 09 (Naizin, 12 monthly periods of 5 steps) the store goes from 60 to 12 slices, each equal to the old slice 5k + 4, and time = -1 read slice 12 of 60, in March, instead of the end of December.
- The solute mass_balance of a MODFLOW 6 GWT run left storage_in and storage_out at 0 and copied the discrepancy rounded to 0.01 %. They now hold the STORAGE terms of the listing, and the discrepancy is recomputed from IN - OUT. On example 09 (Naizin) the January row reads storage_in 0.0390 kg/s and percent_error -1.3e-6 % instead of 0 and -0.00.
- MODPATH pathlines and endpoints were stored in the coordinates of the grid, counted from its lower left corner, while the mesh and the MODFLOW 6 PRT tracks are in the CRS of the project. The corner is now added back: on example 00 (Aber) every x moves by 150562.5 m and every y by 6856762.5 m, and the tracks lie on the catchment. Travel times do not change.
- The outlet of the basin of D was the most drained cell within two rings of the snapped point, whether or not it lay in the delineated catchment. Where the river goes on below the outlet, it closed on a cell outside the polygon and the basin took in the strip around the river. The search now keeps the cells of the polygon when the window holds some. On example 00 (Aber) the basin goes from 502 cells to the 426 of the polygon, and the January discharge from 1495 m3/day to 1146 m3/day.
- A second Project.simulate on one project reused the catchment, the data and the mesh of the run before, even when its set changed a section they are built from, such as geographic, data or mesh, and a changed simulation.time kept the time grid of the project. Such a run sealed the model of the run before under its own configuration. On example 00 (Aber), simulate(set={"geographic.catchment.buff_area": "30% of sqrt(area)"}) after a first run sealed 980 cells, it now seals the 1 548 cells of the same run made in one go, with the same values and solution key. A plain simulate after it is back to 980 cells, and a simulate that ends the year on 2017-06-30 seals the values of the same run made in one go.
- A change that switched a lake, a cutoff wall or a flow barrier on or off, or moved its line, kept the mesh built before it, in a second Project.simulate and in the lab. Such a run sealed the mesh of the run before under its own configuration, with the same solution key as a run made in one go. On the island of the tests, a lake switched on after a run without it sealed 130 cells, it now seals the 477 cells of the same run made in one go. Switching on a stream boundary rebuilds a mesh read from a file too.
- The fields network_agreement and downslope_distance of a run compared the simulated network with the complete map, whatever map the calibration scored. They now read the map in the cost of the sealed output, the permanent one under map.calibrate_on = "permanent". On a run that sealed several network outputs they read the output and the window of the phase that promoted it, where they read the first output. On a 64.6 km2 catchment calibrated on the permanent map, the cells mapped only go from 966 to 128, the count of the best trial. No sealed number moves, the two fields are rebuilt when read.
- In a staged calibration, a phase that samples property profiles only built its model once, before the values an earlier phase froze were written, and each trial rebuilt only the profiles it sampled. So the trials of the later phase, and a run promoted from a kept solve, solved at the value of the file while config.resolved.toml showed the frozen one. Each trial now rebuilds the frozen profiles too, and a frozen value that is no profile builds the model per trial. On example 04 with K frozen at 1.006e-4 m/s, the Sy stage solved at the 5e-5 m/s of project.toml and found Sy 0.0266 with NSE 0.962; at the frozen K it finds Sy 0.0253 with NSE 0.958. The phase scored on heads and the one scored on crossings gave the same Sy trials to the last digit, they now differ.
- The auxiliary steady solve that sets the initial heads of a MODFLOW 6 or MODFLOW-NWT run with [flow.ic] kind = "steady_state" always starts from the top of the model. It used to start 0.01 m below the top when [flow.runtime] set backend = "petsc" and surface_interaction_model = "vi_obstacle", two Boussinesq settings that MODFLOW does not use. Only that combination changes, by the order of the head closure of the auxiliary solve (at least 1e-3 m for MODFLOW 6, headtol, 1e-4 m by default, for NWT); no example, reference or validation case uses it.
- The start head of a run that restarts from another one is written to MODFLOW 6 as a double precision binary array, and its lake stages with all their digits, no longer rounded as text. Heads move by about 1e-9 m and lake stages by up to 5e-9 m.
- Run.recharge_forcing() returned the mean over the active cells of the recharge volume of each cell, in m3/s. It now returns the rate over the domain, the volumes summed and divided by the area of the active cells, in m/s. On a mesh of equal cells this divides the old value by the cell area: on example 04 (cells of 5 625 m2) February 2000 goes from 5.10e-5 m3/s to 0.78 mm/day. On a mesh of unequal cells a large cell no longer weighs like a small one.
- MODFLOW 6 with SFR storage: a run that restarts from another one, and each window of a chain, gives each reach the stage it ended on as INITIALSTAGES, read from final_state, where the reach used to start from the stage the package computes. On a two-window chain the head of window 2 moves by about 1e-4 m, and the chain then differs from the run in one piece by 6e-10 m. A source run of a pre-release of 2.0 has no final_state, and its reaches start as before.
- The catchment series and budget_over count the inflow and the outflow of each element (layer, cell) on its own, as the extractors do, where the catchment series summed the layers of a cell first. A drain only leaves the aquifer, so the discharge does not move: 0 on the six reference runs and on two runs of example 04, all one layer. On a multilayer run the inflow and the outflow of a term whose sign changes between layers move, and their difference does not.
- The catchment series and budget_over drop a non-finite element (layer, cell) alone, where a pre-release dropped the whole cell when one of its layers held a NaN, so the discharge of a multilayer run whose drain cell holds a NaN in one layer now counts its finite layers. A time step with no finite element under the weights gives NaN, where a pre-release gave 0, and a family such as storage is NaN on a step where one of its terms is NaN. A run of one layer with finite fluxes does not move: 0 on the six reference runs.
- The root interval of a bisection counts in n_trials and n_within the distinct points of the search variable that solved, where a pre-release counted the solved trials, so a point solved twice counts once and keeps its first cost. 0 cases out of 3,000 searches move.
- The MODFLOW 6 discharge of a run with a lake and no SFR was the lake outlet alone. On a three-month valley with a buffer it was 3.855e-05, 3.856e-05 and 3.855e-05 m3/s and is now 0.100996, 0.143696 and 0.087693 m3/s, about 2 600 to 3 700 times more. A run with SFR, with or without a lake, does not move.
- The Boussinesq discharge on the island of the test suite, over three months, was 4.2e-9, 9.6e-10 and 4.2e-11 m3/s and is now 0.012709, 0.025505 and 0.010800 m3/s, where MODFLOW 6 on the same mesh reads 0.011417, 0.023888 and 0.009734 m3/s. Any score of a Boussinesq discharge changes with it.
- A Boussinesq calibration trial on a mesh wider than its catchment scored the sum over the domain, 2.0 times the published series on an island cut in half. It now scores the published series. With no buffer nothing moves.
- Boussinesq budget/drain and budget/surface_excess change sign and keep their size. The signed fields now close against the change of storage, to 3.7e-7 of the recharge on the steady period, where they were off by 1.48 times the recharge. Steady runs and the MODFLOW solvers do not move.
- A date written on a stamp belongs to the period that the stamp closes, so a network output whose time falls on a stamp reads one period earlier. With time = "2002-10-01", distance_gap goes from 86.32 to 79.08 m (-8.4 %) and D_optim from 142.4 to 139.2 m (-2.2 %). A date inside a period does not move.
- A window that ends on a stamp keeps one period fewer. 2001-01-01 to 2002-01-01 on a monthly run is 12 periods, where it was 13, and February 2000 reads 1 simulated value and 29 measurements, where it read 2 and 30.
- The soil reservoir defaults move: alpha from 0.6 to 0.45 (FAO-56 table 22, cereals and maize) and flow.sinks_sources.etp.extinction_depth from 1 m to 2 m. A file that writes these keys reads as before. The basin mean that the soil reservoir prints also gives each SAFRAN cell its share of the catchment. On example 04, 2015 to 2020, for a capacity of 50, 100, 150, 200 and 250 mm, the soil recharge was 443, 392, 356, 325 and 295 mm/year and is now 443, 389, 350, 315 and 280 mm/year: the shares add 7 to 9 mm/year and the lower alpha takes back 7 to 24 mm/year. The discharge of step 6 of example 04 (K = 3.16e-5 m/s, Sy = 0.04) goes from NSE log 0.903 to 0.932, KGE 0.911 to 0.947 and NSE 0.904 to 0.929, and its July to September bias from +0.022 to 0.000 m3/s.
- A tie on the cost in the last phase of a search promotes the trial that the search answered. On the shipped mesh of example 04 the promoted K goes from 8.058e-5 to 7.962e-5 m/s (-1.2 %), and on 30 x 30 from 1.4678e-4 to 1.5034e-4 m/s (+2.4 %). A phase before the last does not move.
- A calibration with no pin on the protocol follows 1.3: the map is cut to the catchment and the network is rasterized from the heads of the observed streams. On the shipped mesh of example 04 every K and cost is the same, and the heads examined fall from 154 to 29. On 30 x 30, J at the best trial goes from 11.0 to 50.3 m.
- catchment_mismatch changes meaning and enters no cost, and the number it held is now basin_mismatch. On the shipped mesh of 21 406 cells 0 becomes 0.37 %, and on 30 x 30 it becomes 11.0 %.
- calibration.precision writes a relative fatol, so Nelder-Mead stops on the same simplex two trials earlier. On example 04 the calibrated Sy goes from 0.04411 to 0.04296 and 1 - nse_log from 0.083976 to 0.083988, with two solves less. K does not move.
- Each edge of a time grid with a step in months or years is the start plus k steps. A start on the 29th, 30th or 31st drifted, because each step was added to the previous edge: from 31 January the periods began on 28 February, 28 March and 28 April, and they now begin on 28 February, 31 March and 30 April. A start on the 1st to the 28th, and a step in days or hours, give the same grid as before.
<!-- numbers:end -->

- No number moves for MODFLOW 6 on example 04 (the 55 arrays, `timeseries`, `budgets` and the 11 scores, NSE 0.9345), nor for a run with no override.
- A Python calibration without phases and with a `linearized` width now pays one model run per parameter plus one at the optimum. Search results and costs are unchanged.
- `run_calibration_api_daily.toml` ranks its five K on 2016-2018 instead of 2016-2020. The size of the change was not measured.
- At `parallel` above 1 trial costs are equal to the last digit, with 63 trials checked at widths 2, 4 and 8 on example 04. Peak memory at width 8 is 6.5 GiB.
- `scipy_de` at width 4 needs more evaluations than at width 1 for the same late precision, up to 1.5 to 5 times, and wins when solves dominate. `tpe` with `constant_liar` is neutral at width 2 and better from 4.

## [v2.0.0a5] - 2026-10-13

This alpha adds a daily soil reservoir for the recharge, a new way to draw the observed network from its heads, and a computational top for MODFLOW 6. It also removes the burn of the mapped network into the DEM and fixes many Boussinesq and validation errors.

### Added
- `[flow.sinks_sources.recharge.soil]` computes the recharge from a daily soil reservoir fed by the rain and the ETP, instead of the SIM2 drainage. It works with MODFLOW 6 only. Main keys: `ru` (required, calibratable as `soil.ru`), `alpha`, `kc`, `impervious_fraction`, `bypass_fraction`, `transit_time`, `spinup`.
- `hmp run <file> --until load_data` checks the soil alone. It prints the budget in mm/year and the recharge for `ru` from 50 to 250 mm, and writes no run. The section refuses what would count water twice and says what to write instead.
- Soil reservoir options: `curve_number` adds a runoff in the manner of HELP, with `runoff_time` and `runoff_lag`. All are calibratable and off by default. `[data.soil_capacity]` spreads `ru` over ten classes inside each SAFRAN cell. Example 04 gains `step6_soil_reservoir.toml`.
- `[geographic.catchment].dem_resolution` aggregates the DEM to a coarser cell size (for example `"75 m"`) before anything is delineated. A value finer than the DEM pixel is refused.
- `observed_rasterization = "heads"` draws the mapped network from its heads only, so the path of a field, a ditch or a rectified reach no longer counts as model error. Each trial publishes `n_heads`, `n_heads_lost`, `head_snap_p90_m` and `heads_trace_near_map_share`. The figure `observed_network_heads_map` shows the result.
- The dam foot of a lake with a declared spillway is a forced head of the heads rule. It comes from the model, never from the observed map, and is counted in `n_forced_heads`.
- `source = "explore2"` for `[data.precipitation]` and `[data.etp]` reads a local DRIAS Explore2 NetCDF.
- `[[data.dem.sources]] source = "ign_geoplateforme_dem"` takes `dataset = "rge-alti"`, the RGE ALTI at 5 m (default) or 1 m. Large requests are refused with their size.
- `[data.crossings]` lists roads, railways (BD TOPO), ROE obstacles or a custom file. `[geographic.crossings]` notches the generated river network at each road, railway or bridge crossing, except where a dam or weir is declared.
- `[geographic.bed_regularization]` makes the channel bed of the model top never rise downstream. It is off by default and serves both DRN and SFR.
- `[geographic] dem_correc_type = "capped_breach"` conditions the routing DEM with a bounded breach (`max_depth` 0.5 m, `max_distance` 200 m). `fill` stays the default.
- `[modflow6.sgrid.top_sampling] mode = "zonal"` now also works on a structured grid coarser than its DEM.
- Calibration: `method = "lhs"` (Latin hypercube, sized by `method_options.n_samples`, `max_iter = "auto"` budgets exactly `n_samples`). `extinction_depth`, `impervious_fraction`, `runoff_lag` and the depth profile `K.characteristic_depth` can be calibrated.
- `[calibration] persist_trial_series = true` writes the simulated and observed series of every scored trial under `sessions/<name>/trial_series/`. It is off by default.
- `hmp calibrate --check` refuses an `observes` station that no data source lists and a scoring window with no date of the run (exit 14). It warns when `da_mh_gp` is scored on a metric other than `rmse`.
- `hmp config resolve FILE` prints the TOML a `base_config` chain resolves to. The directive `key__merge = [...]` merges a list of tables with the inherited one.
- `hmp config schema --editor [--out FILE]` writes a JSON Schema for editors. It accepts `base_config`, `__append`, `__delete`, `__merge` and quantities with units.
- `hmp viz show --opt NAME=VALUE` sets any figure option. Every figure takes `title` and `show_run_name`.
- `hmp catalog import --as NAME` names the project of an imported run.
- Python API: `hmp.run(path, name=...)` names a run from a TOML path. `hmp.read(run, field, time=...)` takes a date, `"first"`, `"last"` or an integer. `hmp.read(run, "particles")` returns the particle paths. The `sfr_reaches` table has a `downstream` column.
- `flow.partition_release_depth_m` sets the depth scale of the regularized partition of the Boussinesq solver (0.05 m by default).
- Exit code 23: a testbed or regional lab with a failed case ends with `FailedCasesError`, after writing every artifact.
- `[context.geology] path` in a catchment report names the geological map for the legend.
- Validation: new cases `stream_depletion_glover_balmer_2d`, `hantush_recharge_mound_2d` and `linearized_unconfined_boundary_periodic_1d`, new variants `modflow6_voronoi` and `boussinesq_local`, and a nightly PETSc job. The Validation page shows the measured value, threshold and error maps of each case.
- Documentation: Understand pages, a glossary, reference pages for calibratable parameters, minimal files, exceptions and exit codes, and a Get started quick start. Every `hmp` command shows an example in `--help`. The data-source registry states each licence.

### Changed
- A run keeps its whole per-cell budget by default, storage terms included. The developer key `[simulation.results] keep_per_cell_budget = false` keeps only what the run's figures, exports and outputs read. A calibration that saves runs keeps the whole budget for the best run only.
- `[simulation.results.derived]` and `[simulation.results.budget]` are dropped on load with one line. `hmp doctor --fix-config` removes them from the file. Every derived field is now rebuilt on read.
- MODFLOW 6 reads a computational top, so every top-layer cell has the same thickness. Under Newton, a thickness that varied between cells gave too low a transmissivity. Package elevations, initial heads and the stored run keep the ground.
- `observed_rasterization` now defaults to `"heads"`. Write `"crossing"` to reproduce the rule of the paper.
- Every MODFLOW 6 and MODFLOW-NWT build makes the descent D, and every flow path reader follows it. D is stored in `fields.zarr/mesh/descent_*` and read by `Run.descent`. Boussinesq also stores D for a raster run.
- A steady run (`flow_regime = "steady"`) is one stress period over the whole `[simulation.time]` window, whatever `step_value` says.
- A list of tables in a child TOML replaces the inherited list. Write `key__merge = [...]` to merge tables or `key__append` to extend.
- `solver.backend` follows the flow process of `[[simulation.process]]` when the file does not set it. Two different names are refused.
- `flow.runtime_backend` defaults to `"auto"`. Boussinesq runs the dense `local` engine up to 400 cells and `scipy_sparse` above. An explicit `local` or `scipy` on a larger mesh stops with `IncompatibleCapabilitiesError`.
- MODFLOW-NWT defaults to the chi-MD linear solver (`linmeth = 2`). With GMRES a stiff recession could be accepted as converged with a frozen head. `fluxtol` is now in m3/s, with a default of 500 m3/day.
- `[modflownwt.sgrid.top_sampling] mode = "zonal"` needs `channel_source = "none"`.
- The run identity that decides whether `hmp run` skips an identical completed run now covers every input file hash and the package version, and no longer the run name. `hmp.run(cfg)` without `name=` uses `[simulation] name` and skips an identical run like `hmp run`. `force=True` computes it again.
- `hmp.run` raises `CatalogError` when the catalog cannot be opened after a finished run. `hmp.calibrate(path)` returns a `CalibrationReport` for a file without phases (`return_report=False` gives the dict).
- A pipeline step failure exits with the code of its cause (16 for data, 15 for solver) instead of 1.
- The NSE on log discharge is named `nse_log` everywhere. `hmp catalog reindex` renames stored rows, and `@best:log_nse` is refused.
- `@best`, `@worst` and `Catalog.best/worst/rank` follow the direction of the metric. A metric with no declared direction is refused.
- Under `coverage_policy = "warn"` or `"ignore"`, a period before the first sample takes that sample instead of stopping the run.
- `hmp config check` refuses a type in `data.types` without its `[data.<type>]` section. `[testbed]` and `hmp report catchment` files refuse unknown keys (exit 14 for the report).
- `hmp data get <variable>` without `--source` takes the one source that downloads.
- A calibration that samples a recharge parameter writes the RCHA of each trial in its own folder and removes it with the trial.
- Example 21 loses the burn and the top conditioning keys. Every calibration of example 21 must be redone.
- A negative numeric `first_clim` is refused when `negative_to_evt` is false.
- The reports and figures of the comparison, network, overview and catchment pages are written in English.
- The technical note is cited as HESS 30, 5571-5592 (2026).

### Removed
- `[geographic.enforce_streams]`, the burn of the mapped network into the routing DEM, with its drift check and download. A file that declares it is refused. The geographic cache changes for every project, so each rebuilds its geographic tree once.
- `[geographic.snap_streams]` and everything built for it. A file that declares it is refused.
- `[modflow6.sgrid] condition_top`, `condition_top_epsilon`, `network_safety_net` and `max_channel_lowering_m` (and their `[modflownwt.sgrid]` copies). The solver top is never conditioned. `rectify_on_mesh` no longer needs `condition_top`.
- `stream_threshold_km2` and `stream_threshold_cells` of `[flow.sinks_sources.sfr.<id>]`. SFR traces its reaches on the network whose threshold is in `[geographic.river_network]`.
- `diagonal_neighbors` of point and cell calibration outputs. The network outputs keep it.
- The top-level `[persistence]` table. Write `[simulation.results.persistence]` or `[calibration.persistence]`.
- `calibration.outputs.<name>.cell_id`, which every run refused. Use `row` and `col`, or `support = "point"` with `x` and `y`.
- `transport.modpath.parameters.track_dir = "custom"`, `fill_method` of the CSV forcings, the `id` of `[data.lake_bathymetry]` and `[data.lake_geometry]`, and several site_selection keys. Each is refused with what to write.
- The one-way pass that lowered the downstream top of SFR reaches, by up to 29.8 m.
- The `geology_field` keyword of `discretize_fieldparam_on_sgrid`. Use `support_field`.
- The user guide pages of the documentation. Old URLs redirect to the matching reference, Understand or Theory page.

### Fixed
- Time steps: a stress period cut into steps now stores the head of its last step and every flux as the length-weighted mean of its steps, for MODFLOW 6, MODFLOW-NWT and Boussinesq. A run of one step per period is unchanged. A MODFLOW 6 run with a lake or stream network and several steps per period no longer fails at extraction.
- A transient Boussinesq run now solves its first period at steady state (`flow.first_period_steady`, true by default), stamps each period at its end, and honors `simulation.time.substeps_per_period` with every engine.
- A Boussinesq cell with an imposed head takes no recharge and no surface release. A well or drain on such a cell does nothing, as in MODFLOW, and the run warns. Heads are unchanged.
- The default Boussinesq surface closure released water far below the ground. It now follows the depth of the water table with `flow.partition_release_depth_m`.
- Boussinesq derives an undeclared drain conductance as `K * cell_area / solver.drain_bed_thickness_m`, like MODFLOW. Its `budget/constant_head` field is now signed positive into the aquifer.
- With `grid_dual = "voronoi"` (default on a Gmsh mesh), MODFLOW 6 places wells, side boundaries and the stream boundary on the Voronoi cells it solves. Before, a run could stop on an out-of-range cell or put a well in the wrong cell.
- The channel mask of the zonal top covered the whole catchment. A zonal run now gets a higher top on its hillslopes.
- The water budget of a MODFLOW-NWT run is read, so a calibration threshold on the budget now applies to it.
- `first_clim` sets the rate of every steady stress period and no other, under all three solvers.
- `simulation.time.coverage_policy` applies to every forcing record. A record that ends early stops the run under the default `"error"`.
- A forcing record whose time index is not in nanoseconds took the last sample for every period. It now takes its own samples.
- A forcing value written with its unit (`'100 m**3/day'`) is no longer scaled a second time by `units`. Lake and SFR rainfall and evaporation are read as rates in length per time. A negative lake rainfall, evaporation, runoff, inflow or withdrawal is refused.
- A calibration of `flow.sinks_sources.recharge.values` reads its bounds in the unit of `recharge.units`, not in m/s.
- `hmp run` now skips an identical completed run as documented. A resume in another process no longer stops on a changed workspace fingerprint.
- A data variable in `[data]` that cannot be loaded stops `hmp run` with exit code 10, 14 or 16, where it used to be logged with exit code 0. `hmp run --frozen` stops with exit 16 on a missing lock entry, cache miss or digest mismatch for every variable.
- A custom DEM, geology file or river network without a CRS is refused (exit 16) with the command that writes one. It used to be labeled EPSG:2154 or EPSG:4326.
- A side, ocean or stream constant head below the bottom of its cell stops the run before the solver, for MODFLOW 6 and MODFLOW-NWT.
- `hmp calibrate` prints the calibrated values, their interval and the cost for a file without phases. `--list-phases` prints one line for the single search.
- `hmp dev rank` works again. `hmp catalog watch` no longer shows live runs as `[STALE]`, and a run stopped by Ctrl+C or SIGTERM is marked `failed`.
- `nse_seasonal` and `reservoir` scored NaN on a monthly series. The summary columns `nse`, `kge`, `rmse` and `r2` of `v_simulation_summary` were empty for runs scored on discharge.
- Network and seepage figures render again on a run with several layers, and `sfr_longitudinal_profile`, `difference_map` and `side_by_side` are repaired.
- A run on an unstructured mesh keeps its K, Sy and Ss fields under `derived/` again.
- Wells declared without `"wells"` in `flow.active_sinks_sources` are refused by `hmp config check`. A mesh along the rivers without a `[geographic.river_network]` threshold is refused with the key to set.
- Runs recorded before the new refusals rerun and resume again, because their stored configuration is migrated when read.
- Validation references and thresholds were corrected for the drainage, island, pumping, Brutsaert and Ogata-Banks cases. Their errors now compare what the model computes.

### Numbers
- MODFLOW 6 heads change on every model whose thickness varies (`flat_substratum`, `raster_substratum`, `raster_thickness`, a zonal top). The head RMSE against MODFLOW-NWT on the Nançon was 0.16 to 0.31 m before. MODFLOW 6 calibrations made on such geometries are not comparable. Example 04 is unchanged.
- Soil reservoir on the Nançon, daily 2015-2020: the KGE of the gauged discharge goes from 0.65 (SIM2 drainage) to 0.79 (`ru = 150 mm`). The mean yearly recharge stays within 3 % of the SIM2 drainage plus runoff.
- Descent D: on example 04 the gauge cell now drains 99.89 % of the catchment, against 0.17 % on the former face graph.
- Boussinesq: heads of the first period of a transient run now differ from MODFLOW 6 by 0.23 m (RMSE) on the natural-mesh test, against 2.6 m. On the natural basin the exported recharge matches MODFLOW 6 to 1e-8, where it was 13.1 % above the forcing. The pumping of a well on a fixed-head side reads 1000 m3/day, not 2000.
- The default Boussinesq closure lost 3.6 % of the recharge of a water table 10 m under the top of a 60 m aquifer. It now loses 2e-9 at 1 m depth.
- Zonal top on the Flume Voronoi mesh: the channel mask now holds 4,197 pixels instead of 146,384. The weekly Flume v2 run no longer converges with its solver settings.
- Example 21 with the breach routing DEM: 97.92 % of the catchment drain cells routed to the river (99.62 % with the burn), outlet discharge 1.127 m3/s (1.147).
- MODFLOW-NWT with GMRES could report a budget off by 200 %. With chi-MD the recession is computed again.
- `capped_breach` against `fill`: the catchment moves by less than 0.1 %, and the agreement with BD Topage moves by 1.74 points on example 04 and 1.22 points on the 25 m Nançon DEM.
- Per-cell budget on the six-year daily Nançon run (21,406 cells): 299 MB, 3.7 times the head. The seepage mask reads in 0.3 s instead of 9.4 s.
- Network heads rule on the Flume Voronoi run: one piece of 5078 cells to the outlet, where `"crossing"` left 1989 pieces.
- Stored values: the budget and derived fields of a stress period cut into steps are now the period mean. A run of one step per period is bit for bit unchanged.

## [v2.0.0a4] - 2026-09-29

This alpha makes stored results smaller and calibration promotion faster.

### Changed
- Time-varying fields are stored in float32 with a rounded mantissa. This is the default
  (`[simulation.results.persistence] field_precision = "compact"`). Use `"exact"` to keep float64.
- A calibration promotes a trial from the solve it already ran. It no longer writes the inputs and
  solves again. The promoted run is the same bit for bit and carries the tag `promoted_from_trial:<N>`.
- Flow-state figures read a field over a range of timesteps with the store opened once
  (`results.run.geographic.field_range`, `field_steps`).
- The CLI banner draws each letter whole in its own color.
- Every file of example 04 draws more figures and writes exports to `share/<run>/` with `[[export]]`
  blocks. The composite calibration draws a cost profile and a distance crossing against K.

### Fixed
- The scan of `data/<variable>/` removes an orphan sidecar when its data file is gone. A sidecar with
  a stated licence or notes is kept. `hmp data check` tells which case applies.
- A calibration whose gauge comes from an API cache promotes its runs again. It failed on the second
  launch because a station location held numpy values the catalog could not write as JSON.

### Numbers
- Compact storage costs at most 2**-17 of the value, under 1 mm on a 130 m head. The NSE of example 04
  moves by 7e-8. A daily 6-year run goes from 1375 to 397 MB and a monthly one from 16 to 5.5 MB.
- The 15 figures of a daily example 04 run render in 17 s instead of about 2 min, with the same pixels.
- A promotion on the daily API grid of example 04 saves about 7 min of solve.


## [v2.0.0a3] - 2026-09-29

This alpha fixes concurrent runs, parallel calibration and several wrong budgets and figures.

### Changed
- On a terminal, a console log line starts with a glyph for its level: `✗` error, `!` warning,
  `›` milestone, `·` debug. A pipe keeps the `[WARNING]` labels.

### Fixed
- Several runs of one project can run at once. Each run or calibration session works in its own
  `.hmp/scratch/<config>.p<pid>/`. Before, concurrent runs lost each other's files.
- A calibration whose promotion fails now exits 21 (`CalibrationError`) from `hmp run` and
  `hmp calibrate`. It used to print "done" and exit 0.
- `hmp example add 04` merges its stations into `data/<variable>/<variable>_custom_LOC.csv`. Without
  them the hydrometry, recharge and runoff loads failed. Existing rows stay unless you pass `--force`.
- `parallel` alone now runs calibration trials side by side, and a phase takes the `[calibration]`
  `parallel` and `batch_size` unless it sets its own. `scipy_nelder_mead` and the root search use it.
- `flux_timeseries`, `water_budget` and the testbed budget metrics read one budget zone, the
  catchment or the domain. They used to sum both and count the catchment water twice.
- The calibrated discharge adds a gridded runoff such as SIM2 with `extent = "watershed"`. The
  objective scored the drain alone against the total gauged flow and pushed K to the lower bound.
- Every run a calibration promotes keeps its watershed, and a network output whose `time` is a date
  is redrawn at that date. Both used to make the promotion or its figures fail.
- A figure that does not apply raises `FigureNotApplicable`, and the batch skips it with its reason.
- Calibration figures read the session journal, mark the returned trial and carry axis units. The
  `rise` option of `parameter_cost_profile` is removed.
- A GeoPackage or Shapefile export of `simulated_active_network` holds the active cells only.
- `hydromodpy.__version__` reads the checkout's `pyproject.toml`, and `Run completed` prints the run
  duration. The `if_exists = "replace"` help now describes what `replace` does.

### Numbers
- A budget that summed both zones drew 1.68 m3/s of recharge for 1.09 on the domain and 0.59 on the
  catchment. It now reads one zone.
- On the Nancon bounds, a root search at `parallel = 4` takes 6 rounds (20 solves) instead of 15,
  and two roots take 8 rounds (26) instead of 24. With `parallel = 1` the search is unchanged.
- On the composite of example 04, 8 trials at `parallel = 4` take 278 s for 695 s of solves.


## [v2.0.0a2] - 2026-09-28

This alpha adds a general `[[export]]` mechanism and a two-bound, transient network calibration.

### Added
- `[[export]]`: one block per export request (`variables`, `time`, `period`, `format`, `folder`,
  `file`, `crs`, `resolution`, `layer`, `nodata`). The format follows the data. `format` also takes
  `package`, `stac`, `rocrate` and `prov`.
- `hmp export SIM_REF [variables...]` takes the same options. `--list` prints what a run can export.
  The catchment, mapped networks, `watershed_dem`, the water budget and `simulated_active_network`
  are exportable.
- `[display] time` and a per-figure `time` name the instant a map draws, as a date, `first` or `last`.
  `hmp.figure(..., time=...)` and `hmp viz show --time` take it too.
- A network calibration output takes an ISO date in `time`, and `normalize_cost = true` on
  `distance_gap` and `distance_mean` divides by the validity length.
- A network output takes a minimal (permanent) map beside the maximal one, as a file
  (`minimal_stream_geometry_path`) or with `minimal_observed_network = "data.hydrography"`.
- The transient two-bound mode `[calibration.outputs.<name>.extent]` scores a maximal and a minimal
  extent per calendar year. The bisection closes one root per bound and returns their weighted
  geometric mean (`weights`). `max_iter = "auto"` budgets both roots.
- `validity_length` on a network output, `"auto"` or a length such as `"150 m"`, sets the Eq. 4 bound.
- `[geographic.snap_streams]` (`off` by default, `diagnose`, `apply`) moves the mapped network onto
  the talwegs of the criterion graph, with two figures that show what moved.
- Figures `network_extent_bounds_map` and `hydrographic_network_permanence`. A calibration ends with
  a short recap and writes `methods.md`.

### Changed
- `optimizer_kwargs` is now `method_options` and `*_engine_options` are `*_method_options`. The
  per-figure `timestep` is now `time`. Old names load, and `hmp doctor --fix-config` rewrites them.
- An old `[export]` table or `[[export.artifacts]]` loads as `[[export]]` blocks.
- `[geographic].dem_correc_type` defaults to `"fill"` instead of `"breach"`. A file that writes
  `"breach"` keeps it.
- `matching_hydrographic_network` is version 1.2, and a pin on 1.1 is refused.
- With both maps, a one-state network output is scored on the minimal map, and the maximal map is
  published as a validation outside the cost. roptim is always Doptim / h_obs.
- Promoted calibration runs are named `<simulation name>_<phase>`.
- `hmp config template` without `--modules` writes every module, `[calibration]` included.

### Removed
- `hmp data export`, `hmp data export-package` and `hmp catalog export`. Use `hmp export`.
- The `[export]` format toggles, `output_dir` and `[[export.artifacts]]`.
- `roptim_max`. Loading drops `roptim_max = 2` and refuses other values.
- `geometry_from_run`. Use `network_maps_from_run`.

### Fixed
- `hmp calibrate --check` names an option a phase-two method refuses before phase one spends its budget.
- `flux_timeseries` draws each flux over its own period instead of one period late.
- Exported NetCDF files carry the mesh size and ACDD metadata. The simulated discharge is exported
  under `catchment` instead of `_catchment`.
- A station read back from the data cache keeps its variable. A Hub'Eau gauge was lost from the
  second run on. A station named in `station_ids` survives the watershed mask.
- An IGN BD ALTI DEM sets its sea to nodata, so the breach step can route it.

### Numbers
- The default `dem_correc_type = "fill"` changes the DEM, so calibration results move. The renames
  change every calibration `params_hash` once.

## [v2.0.0a1] - 2026-09-28

Version 2 rebuilds HydroModPy around a project TOML, the `hmp` command line and a catalog of runs.
It adds lakes, streams and flow barriers in MODFLOW 6, a calibration engine and a data layer.
This first alpha adds the stream-network calibration.

### Added
- MODFLOW 6 Lake (LAK) with stage, bathymetry abacus and bed leakance, a bathymetry raster that
  lowers the cell bottoms under a lake, and `variable = "lake_level"` for calibration.
- Streamflow Routing (SFR) with water movers (MVR) that feed a lake, and horizontal flow
  barriers (HFB) such as a dam cutoff wall.
- A top-level `[export]` section, `domain_extent` (`box`, `watershed_buff`, `watershed`) and a
  mesh `lake_refinement` block.
- `geographic.catchment.buff_area = "N%"` enlarges the catchment by N per cent, as in
  Abherve et al. (2023). A distance reads `"150.0 m"`. `from_outlet` and `from_polygon` default to `"10%"`.
- A raster substratum. `[data.substratum]` holds one raster in meters, read by the depth models
  `kind = "raster_substratum"` and `kind = "raster_thickness"`. Both take `offset` and
  `min_thickness`. The raster must cover every cell of the domain.
- The aquifer geometry can be calibrated with `[calibration.parameters.thickness]` and
  `[calibration.parameters.substratum_elevation]`. `hmp config targets` lists what is available.
- Stream-network calibration reports more. Each trial publishes `d_sat_m`. A search on K alone also
  gives `k_over_r`, `k_optim_m_s`, `t_over_r_m` and `t_optim_m2_s`. The report gives the Eq. 4
  verdict (`roptim_verdict`), the final `bracket` of a bisection and whether the search converged.
- Network outputs take `observed_rasterization`. The default `"crossing"` scores J = 0 for a model
  that reproduces the map. `"touch"` replays older sessions.
- A phase declares `regime = "steady"` or `"transient"` instead of overriding the time grid. It also
  takes its own `uncertainty` keys, and `objective_blocks` accepts a table of shares.
- `hmp calibrate` prints the share of the cost each objective block took. On the example 04
  by-hand session, the best trial takes 37 % hydrograph and 63 % network.
- `hmp calibrate --list-phases` shows the method, uncertainty width and objective blocks of each
  phase. `hmp calibrate FILE --expand` prints what a protocol unfolds into.
- `snap_radius` on a discharge output of `support = "point"` or `"cell"` moves the gauge onto the
  most accumulated cell within that radius. It is off by default.
- `hmp data get` serves data without a project, from a request file or from
  `hmp data get <variable> --bbox ... --crs ... --out DIR`. It writes one file per variable and
  source, plus a `request.json` with sha256, CRS, box and period. The `data-request` process
  (`hmp process run data-request --job DIR`) is its job form.
- Figures `recession_power_law`, `residence_time_distribution`, `mass_balance_error` and
  `concentration_boxplot`, and six calibration figures such as `calibration_convergence`.
- The twelve v1 examples run again in the current format.

### Changed
- `hmp run <calibration.toml>` now runs real MODFLOW simulations. `save_runs = "best_n"` promotes
  only the best trials to full runs.
- `[simulation].run_id` and `on_collision` are refused. Use `[simulation].name` and
  `[simulation].if_exists`, which now defaults to `version`. `hmp doctor --fix-config FILE.toml`
  migrates the old keys.
- Unstructured MODFLOW 6 grids now build a Voronoi/PEBI dual by default, with about half the cells.
  Set `grid_dual = "triangle"` for the old grid. MODFLOW-NWT and Boussinesq are unaffected.
- Raster, VTU and shapefile auto-export now writes the last timestep. Set `[export].times = "first"`
  for the old behavior.
- `method` no longer defaults to `grid`. Calibration picks `bisection` for one log-space parameter
  scored by signed network distances, `scipy_nelder_mead` otherwise. `optimizer_kwargs` need `method`.
- `max_iter` and `steady_max_iter` default to `"auto"`, the worst-case count of a bisection. A
  search that hits `max_iter` gets one extension of half its budget. If still open, it is reported
  not converged, freezes nothing, and a phase that depends on it is refused.
- A network output reads one state, `time = "last"` or `"first"`. `"all"` and date lists are refused.
- The network criterion descends D8 by default (`diagonal_neighbors = true`) and reads one surface.
  Each trial publishes `catchment_mismatch`.
- `[calibration.uncertainty]` `tolerance` and `mode` follow what is scored. A network-only phase
  gets one mesh cell. Other phases get 5 % of the best cost.
- `objective=` must be a `module.path:callable`. Any other value is refused at entry. In Python
  mode, give the metric in `objective_blocks=[...]`.
- `[[data.hydrography.sources]] source = "bdtopage"` now downloads every reach. The old layer
  missed 441 of 694 km over the upper Ille. `typename` is ignored with a warning, and older
  BD Topage downloads are not served again.
- A NetCDF export writes one variable per layer (`<var>_layer<N>` above one layer) so that QGIS
  can read it. `import_netcdf_fields` stacks the layers back.
- `simulation.time.substeps_per_period` stays at 1. One step per period moves monthly discharge by
  4 to 28 % against a refined run, and a discharge calibration absorbs it into the parameters.

### Removed
- `hmp migrate`, `reference_values` in calibration protocols and the `hydromodpy.optimizer`
  entry-point group. Pass your own `Optimizer` to `CalibrationEngine(optimizer=...)`.
- `[modflownwt.tgrid]` and chronicle-driven stress periods (`genmtd = "from_chron"`, per-period
  `ntsp`/`tsmult`). `hmp doctor --fix-config` drops the section.
- `geographic.bottom_path`. `hmp doctor --fix-config` moves it to `[[data.substratum.sources]]`.
- The `data-fetch` process. `data-request` replaces it and serves every `[data]` variable. Its
  report is `outputs/request.json`, and a chain links `extent.mask`.
- The sources `hubeau-piezometry`, `ign-bdalti` and `sim2-precipitation`. Use their `[data]` section.
- `DataManagers` and the analytical mock evaluator. Custom metrics use `objective = "module.path:fn"`.
- `[[testbed.variant]]` and `[[testbed.variant_from_catalog]]`, with the outputs `variant_id`,
  `variant_label` and `variant_count`. Use `[[testbed.case]]` and `case_id`, `case_label`, `case_count`.
- The Chèze lake project `19_cheze_reservoir` and the `new_to_sort` projects leave `examples/`.

### Fixed
- A stress-period stamp is the end of its period. Fluxes are now compared with the mean of the
  previous period and states at the stamp. Fit metrics, scores and figures follow.
- MODFLOW 6 adaptive time stepping hit the wrong stress period and ignored the requested
  sub-stepping. RMSE against the erfc closed form falls from 0.0481 m to 0.0035 m.
- MODPATH times from MODFLOW-NWT were labeled days but stored in seconds. Travel times and
  residence-time figures were off by a factor 86400.
- Geology is requested over the buffered box. A zero or non-finite K on an active cell is refused
  with its cause.
- The data cache no longer depends on where `hmp` starts. `hmp data prune`, `remove` and
  `check --fix` delete what they should, and orphan sidecars show in `hmp data check`.
- The BD Topage download no longer drops pages after the first short one, and the hydrography
  cache no longer serves an answer fetched for another question.
- `hmp data export` accepts per-cell budget fields such as `drain` and `recharge`.
- A NetCDF export loads in QGIS in EPSG:2154. Re-exporting onto an open file no longer truncates it.
- The PyHELP NetCDF export uses `recharge` and loads. A custom gridded source passes only its variable.
- A phase that lists an already calibrated parameter starts from the frozen value, on `cma_es` and
  `scipy_nelder_mead`. The later phase wins and the report names it re-opened.
- `hmp example add 04` works again, and `hmp viz show --output X` says it wrote `X.png`.
- `hmp list` can run beside `hmp run` because `SimulationCatalog` retries on DuckDB lock errors.

### Numbers
- Discharge NSE of the stored example 04 run moves from 0.531 to 0.665, and the stage-two
  `nse_log` from 0.595 to 0.731, because of the end-of-period stamp. A monthly run on the Nancon
  was off by 0.167 m3/s on average through the daily product, on a mean of 0.97 m3/s.
- Unstructured MODFLOW 6 heads and budgets change with the Voronoi default. Rebuild calibration caches.
- With `buff_area = "N%"` on the Nancon, the margin falls from 825 m to 150 m and the box domain
  from 151.9 to 120.4 km2.
- MODFLOW-NWT particle travel times and residence times change by a factor 86400.
- The geographic cache rebuilds once, and the uncertainty width leaves the params hash, so
  calibration caches rebuild once.

---

## [v1.0.0] - 2026-08-10

First stable release of HydroModPy, and the version described in the technical
note submitted to *Hydrology and Earth System Sciences*
([EGUsphere preprint](https://doi.org/10.5194/egusphere-2026-868)). This is the
reference cited by the paper. The `v1.0` branch stays open for `1.0.X` bug fixes
so the paper link always points to a working release, while feature development
continues on `main` as HydroModPy v2.

Install the maintained paper version with `pip install "hydromodpy==1.0.*"`,
which resolves to the latest `1.0.X` patch and never upgrades to the v2 series.

### Added
- First PyPI release published from GitHub, with MODFLOW, MODPATH and MT3D-USGS binaries bundled in the wheel.
- Release pipeline on GitHub Actions: tag/version guard, build, `twine check --strict`, PyPI Trusted Publishing (OIDC) and a GitHub release carrying the changelog notes.
- Weekly cross-platform install and example smoke tests on Linux, Windows, macOS x86 and macOS arm, for Python 3.11 to 3.13.
- Multi-version documentation served at <https://docs.hydromodpy.fr/v1.0/>, rebuilt on every push to the `v1.0` branch.

### Changed
- Repository, issues and CI moved from GitLab to GitHub.
- Documentation moved from ReadTheDocs to GitHub Pages under the `docs.hydromodpy.fr` domain.
- README leads with the pip installation path; authors, affiliations and title aligned with the preprint.
- Upper pin on `numpy` (`<2.5`) for `pysheds` compatibility, and `dask` added for multi-file xarray merges.
- Development status classifier raised to `5 - Production/Stable`.

### Fixed
- MODPATH particle flux is sampled with `rasterio` instead of `whitebox`.
- Interactive matplotlib backend detected through `backend_registry`.
- Watershed object is rebuilt when the stored pickle cannot be read.
- Transport and PyHELP examples run headless, without user interaction.

### Removed
- GitLab CI pipeline and ReadTheDocs configuration.

---

## [v0.3.5] - 2026-01-28
### Changed
- Pinned pandas to `<3.0` across pip/conda install files and docs to avoid breaking changes from pandas 3.0.

---

## [v0.3.4] - 2026-01-04
### Added
- Added `install/requirements-docker-light.txt` for pip-only Docker/server installs without IDE or visualization dependencies.
- Added optional Dask handling in SIM2 (chunked xarray only when Dask is available).

### Changed
- HydroModPy now loads display modules only when display features are invoked.
- Dockerfile updated for a light production flow using pip requirements.

### Fixed
- Improved PROJ database detection and fallback (including rasterio data dirs) to reduce `proj.db` layout errors in containers.

---

## [v0.3.3] - 2025-12-03
### Added
- Lightweight conda environment option (`env_hydromodpy_light.yml`) and matching light dependency set in `pyproject.toml` for setups without VTK or Jupyter kernels.

### Changed
- Replaced the former `downslope` helper with `masstransfer` as the single surface routing engine.
- Standardized raster reads on `imageio.v2` and removed deprecation warnings.
- Refactored SIM2 processing for leaner memory use.
- Simplified vedo imports in visualization routines and centralized PyHELP imports inside `watershed_root`.
- HELP3O loading now retries/resolves paths more reliably during PyHELP runs.
- Replace 'imageio' by 'rasterio' to resolve deprecation.

### Fixed
- Pandas warnings in PyHELP CSV ingestion and daily output aggregation (removed deprecated args and axis-based groupby).
- Multiprocessing pools in PyHELP now use a spawn context to avoid fork-in-multithreaded warnings on Python 3.11-3.13.

### Removed
- `hydromodpy.modeling.downslope` module (functionality consolidated into `masstransfer`).

---

## [v0.3.2] - 2025-11-28
### Changed
- Reworked SIM2 workflow: coarse clip without reprojection to trim inputs, resample on that reduced dataset, then final clip/mask with reprojection for clean outputs without wasted time or RAM.
- `disk_clip` now accepts `.shp`, `.gpkg`, and `.geojson`, and SIM2 filename parsing keeps the full variable name before `_SIM2_`.

### Fixed
- `toolbox.load_to_xarray` reprojects when `dst_crs` is provided even without a mask, matching the new SIM2 flow and avoiding extra memory use.
- SIM2 resampling preserves encodings and applies masking with the reprojected DEM consistently.

---

## [v0.3.1] - 2025-11-14
### Changed
- Installation guide reorganized with ready-made command recipes, dual YAML options (runtime vs editable), and clearer guidance for conda-versus-pip setups.
- README now flags v0.3.1 as the stable release and the conda YAMLs pin Python 3.11-3.13 explicitly.
- Add spyder package to the conda environment for users of that IDE.

### Fixed
- `pyproject.toml` now lets setuptools auto-discover all `hydromodpy*` packages so `pip install hydromodpy` (and ReadTheDocs builds) no longer fail if optional submodules such as `hydromodpy.modeling.gr4j` are absent from the current branch.
- Pinned NumPy to >= 2.0 and restricted supported Python to >= 3.11, < 3.14 to avoid incompatibilities with other packages.

---

## [v0.3.0] - 2025-11-06
### Compatibility
- Runtime baseline jumps from Python 3.8.10 to the Python 3.11-3.13 series. Tested on Linux, macOS, and Windows.

### Added
- Logging system with `LogManager` class (replaces all `print()` statements).
- GitHub Actions pipeline for automated builds and PyPI publication.
- Single cross-platform conda environment file (`environment-conda.yml`) for Linux, macOS, and Windows.
- Automatic download of HELP3O binaries on first use (no Fortran compiler needed).
- `MANIFEST.in` for packaging executables, examples, and documentation.
- Pin `PROJ_DATA` and `PROJ_LIB` to the active pyproj data folder to avoid stale `proj.db` files.
- Override external `PROJ_DATA` paths that leave the environment or miss `proj.db` so the environment copy always loads (problem often caused by gdal).
- `pyhelp` CLI now exports `PYHELP_WORKDIR` and `help_example.py --workdir` to stop the Windows crash on Example 10.

### Changed
- Renamed package from `src` to `hydromodpy` following standard Python conventions.
- Replaced GDAL with rasterio for pip-only installation (tested with Python 3.13).
- First version available via `pip install hydromodpy`.
- Conda installation now fully automatic with single environment file (with only conda-forge channels, no pip dependencies).
- Updated all imports in examples (00-11) from `src` to `hydromodpy`.
- PyHELP now downloads pre-compiled binaries instead of requiring Fortran compilation.
- Logging supports three modes: "dev" (DEBUG), "verbose" (INFO), "quiet" (WARNING).
- Replaced deepdish with pickle for serialization.

### Removed
- Platform-specific environment files (`env_pyhelp-0.1_windows.yml`, `environment-crossplatform-3119.yml`).
- Fortran compilation requirements for PyHELP.
- Unused FTP-AQUIFER utility scripts.
- Hard-coded GDAL dependencies.
- Removed obsolete third-party packages (e.g., hydroeval, deepdish) to ensure compatibility with Python 3.11+.

### Fixed
- Normalized example folder names.
- Cross-platform file path handling.
- Suppressed verbose logging from third-party libraries (matplotlib, flopy, etc.).
- PROJ data synchronization in PyHELP NetCDF writer.
- macOS HELP3O binary extraction.

---

## [v0.2.0] - 2025-11-05
### Added
- Added MT3D-USGS support with new `Mt3dms`, `Masstransfer`, and `watershed.transport` modules, included Example 09, and provided executables for Linux, macOS, and Windows.
- Added the GR4J rainfall-runoff calibration toolbox with scripts, figures, and sample data under `src/modeling/gr4j`.
- Added the PyHELP land-surface coupling (API, CLI, preprocessing) together with Example 10 resources and a Windows-only environment file.
- Added Example 11 to run the full workflow from scratch without plots.
- Added the `test/01_test_non-regression` suite and reference outputs for regression testing.
- Added yearly intermittency plus MT3D seepage concentration and accumulated mass to the timeseries exports.
- Added platform-specific conda environment files for HydroModPy 0.1.

### Changed
- Updated `modflow.py` to support elevation-driven decay parameters, optional EVT extinction depth, and creation of the LMT link file when using MT3DMS.
- Updated the hydraulic configuration so it keeps the new decay settings and `exdp` value.
- Updated `modpath.py` particle seeding to center start points, respect `model_folder`, and align forward and backward runs.
- Expanded the `watershed_root` workflow with transport functions, a calibration results folder, MT3DMS helper modules, and the PyHELP preprocessing function.
- Improved `timeseries` handling so recharge and runoff accept scalars, series, or dicts while exposing the new MT3D metrics.
- Updated geographic and hydrography helpers to fall back on existing DEM rasters and clip optional stream inputs.

### Fixed
- SIM2 climate ingestion now uses the current Météo-France variable names and units and exposes the soil drought index.
- Watershed visualizations restore the DEM color bar, scale bar, and labeled watershed overlay.
---

## [v0.1.0] - 2025-10-31
### Added
- **First official release** of the HydroModPy package.
- Established the initial project structure for hydrological/hydrogeological modeling workflows.
- Defined the versioning convention following **Semantic Versioning (vX.Y.Z)**.

---

[Unreleased]: https://github.com/HydroModPy/HydroModPy/compare/v2.0.0...dev
[v2.0.0]: https://github.com/HydroModPy/HydroModPy/compare/v2.0.0a5...v2.0.0
[v2.0.0a5]: https://github.com/HydroModPy/HydroModPy/compare/v2.0.0a4...v2.0.0a5
[v2.0.0a4]: https://github.com/HydroModPy/HydroModPy/compare/v2.0.0a3...v2.0.0a4
[v2.0.0a3]: https://github.com/HydroModPy/HydroModPy/compare/v2.0.0a2...v2.0.0a3
[v2.0.0a2]: https://github.com/HydroModPy/HydroModPy/compare/v2.0.0a1...v2.0.0a2
[v2.0.0a1]: https://github.com/HydroModPy/HydroModPy/compare/v1.0.0...v2.0.0a1
[v1.0.0]: https://github.com/HydroModPy/HydroModPy/compare/v0.3.5...v1.0.0
[v0.3.5]: https://github.com/HydroModPy/HydroModPy/compare/v0.3.4...v0.3.5
[v0.3.4]: https://github.com/HydroModPy/HydroModPy/compare/v0.3.3...v0.3.4
[v0.3.3]: https://github.com/HydroModPy/HydroModPy/compare/v0.3.2...v0.3.3
[v0.3.2]: https://github.com/HydroModPy/HydroModPy/compare/v0.3.1...v0.3.2
[v0.3.1]: https://github.com/HydroModPy/HydroModPy/compare/v0.3.0...v0.3.1
[v0.3.0]: https://github.com/HydroModPy/HydroModPy/compare/v0.2.0...v0.3.0
[v0.2.0]: https://github.com/HydroModPy/HydroModPy/compare/v0.1.0...v0.2.0
[v0.1.0]: https://github.com/HydroModPy/HydroModPy/releases/tag/v0.1.0
