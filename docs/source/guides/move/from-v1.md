# Coming from version 1

Version 1 was a set of Python scripts. You built a `Watershed` object, called `add_*` and
`update_*` methods on it, and ran MODFLOW with `preprocessing_modflow` and `processing_modflow`.
The same choices are now keys of a TOML file. You run it with `hmp run`, and every run is stored
in a folder you can read without HydroModPy.

The version 1 scripts stay on the tag `v1.0.0`. Nothing forces you to move a finished study.
For a new one, start from {doc}`../../start/index`.

## What changes

- Every setting is a key of the file, or of the tables given to `hmp.config.from_dict`. There are
  no setter calls.
- A project is a folder with a `project.toml`. A variant is a second file that names it with
  `base` and states only what it changes, or `--set key=value` on the command line.
- Results go to `runs/<name>/` as Zarr, Parquet and JSON. There is no pickle file to reload.
- Numbers are SI inside. A bare number in the file is in metres, seconds, m/s or m3/s, so a
  version 1 `hk` in m/day is written `"0.5 m/day"` or divided by 86400.
- Data come from the `[data]` table, from a public service or from a file of yours.

## Keys

| Version 1 | Now |
|---|---|
| `Watershed(from_xyv=[x, y, snap, buffer, crs])` | {toml}`site.outlet`, {toml}`site.snap_window`, {toml}`site.buffer`, {toml}`site.crs` |
| `from_shp` | {toml}`site.polygon` |
| `dem_path` | `data.dem = { sources = [{ source = "file", path = ... }] }` |
| `add_hydrography`, `add_hydrometry`, `add_geology` | {toml}`data.hydrography`, {toml}`data.discharge`, {toml}`data.geology` |
| `update_simulation_state('transient')` | {toml}`run.regime`, with {toml}`run.start`, {toml}`run.end` and {toml}`run.step` |
| `update_nlay`, `update_lay_decay` | {toml}`model.layers` |
| `update_thick(30)` | {toml}`model.thickness` |
| `update_hk`, `update_sy` | {toml}`model.K`, {toml}`model.Sy` |
| `update_recharge` | {toml}`model.recharge`, or {toml}`data.recharge` for a record |
| `update_sink_fill` | {toml}`model.drain.skip_depressions` |
| `update_input_particles(zone_partic=...)` | `release` of a `[transport.<label>]` with `solver = "modpath"` |
| `update_model_name` | {toml}`run.name` |
| `postprocessing_modflow(...)` | `[figures.draw]` and `[[export]]` |

The generated {doc}`parameter reference <../../reference/parameters/index>` lists every key.

## Commands

| Version 1 | Now |
|---|---|
| Edit the paths at the top of a script | `hmp init`, or `hmp init --example <name>` |
| `preprocessing_modflow` and `processing_modflow` | `hmp run project.toml` |
| `postprocessing_modflow` and `postprocessing_netcdf` | `hmp export <run> --list`, then `hmp export <run> <variable>` |
| Plot functions of `visualization_results` | `hmp figure <run> <name>`, and `[figures.draw]` |
| Reload a pickle of models | `hmp status`, `hmp show <run>` and `hmp.runs.open` |
| Calibration scripts | `[calibration]`, with {toml}`run.mode` = `"calibration"` |
| Copy a folder of results to a colleague | `hmp publish <run> <folder>` |

## Moving a study

1. Run `hmp init mystudy` and put your input files in `mystudy/inputs/`.
2. Write the site, the depth, the data and the model in `project.toml`.
   {doc}`Example 04 <../../start/example-04>` shows a whole file, section by section.
3. Play it in steady state first. Check the figures, then add the dates and the forcings.
4. Compare with your version 1 results in a notebook.

The numbers are not equal to version 1 to the bit. The recharge, the drains and the meshing were
rewritten, and each change is in the {doc}`changelog <../../about/changelog>`.
