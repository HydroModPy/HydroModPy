# Coming from version 2

The method is the same: a TOML file, `hmp run`, one folder per run. The names, the Python
functions and the files of a run folder changed. A project written for version 2 is refused with
the new place of each of its sections, and a run folder of version 2 is not read (`HMPY.E824`).
Keep the old environment to read old runs, and play the project again to have them in the new form.

## The project file

The sections are now the steps of a run.

| Version 2 | Now |
|---|---|
| `base_config` | `base` |
| `[workflow] mode` | {toml}`run.mode`: `simulation`, `calibration`, `prepare` or `spinup`. The old `overview` is `prepare` with {toml}`figures.report` = `true` |
| `[simulation]` and `[simulation.time]` | {toml}`run` |
| `[[simulation.process]]` | {toml}`solver.name`, and one `[transport.<label>]` per transport |
| `[geographic]` and `[geographic.catchment]` | {toml}`site` |
| `[domain]` and `[flow]` | {toml}`model` |
| `[display]` | `[figures]` |
| `[metrics]` | gone: the window is an argument of `run.score` |
| `data.types` | gone: a data table that is written is loaded |
| `workspace:<file>` | a path from the project folder, or `data:<path>` under the data root |

This is a whole project in the new names, for a catchment cut from a DEM of your own:

```toml
[run]
name = "nancon"
start = 2000-01-01
end = 2002-12-31
step = "1 month"
first_period = "steady"

[site]
name = "nancon"
crs = "EPSG:2154"
outlet = [389285.910, 6816518.749]
snap_window = "150 m"
buffer = "10 %"
conditioning = "breach"

[data]
dem = { sources = [{ source = "file", path = "inputs/dem.tif" }] }

[model]
thickness = "30 m"
K = "5e-5 m/s"
Sy = 0.05
Ss = 1e-5
drain = true
recharge = "0.8 mm/day"

[solver]
name = "modflow6"
```

`hmp check project.toml` says whether a file holds together, and `hmp explain <key>` says what a
key means. There is no converter from a version 2 file.

## The script

| Version 2 | Now |
|---|---|
| `hmp.run_file("project.toml")` | `hmp.run(hmp.config.load("project.toml"))` |
| `hmp.Project(dict)` | `hmp.config.from_dict(tables, root=".")` |
| `hmp.open("runs/x")` | `hmp.runs.open("runs/x")` |
| `hmp.Lab(...)` | `hmp.prepare(project)`, then `dataclasses.replace` on the `Model` |
| `run.note("...")` | `hmp.runs.note(run, "...")`, or `hmp note <run> "..."` |
| `run.read("head")` | `run.field("head")`, `run.series(...)`, `run.table(...)` |

The changes of the command line are in `hmp --help`. The ones you meet first are `hmp status`
for `hmp ls`, `hmp compare` for `hmp diff`, `hmp figure` for `hmp show --figure`, and
`hmp init --example <name>` for `hmp example add`. There is no workspace: a project is a folder.

## The run folder

| Version 2 | Now |
|---|---|
| `config.toml` and `config.resolved.toml` | `config.toml`, each key with the file it came from |
| `inputs.json`, `products.json`, `provenance.json` | `provenance.json` |
| `tables.parquet/` | `tables/`, one Parquet file per table |
| `mesh/` | inside `fields.zarr` |
| `final_state/` | `final_state.zarr` |
| `profile.json` | `profile.parquet` |

{doc}`../../start/first-model` lists the whole folder.
