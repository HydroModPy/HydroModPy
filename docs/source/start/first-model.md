---
run: empty
---

# A first model

This page goes through the file and the run of the {doc}`quick start <index>`, then does the same
from a few lines of Python. Both ways write the same run folder.

## The file and its run

`hmp init` writes a starter `project.toml` and refuses to overwrite one that exists. The
starter models a synthetic catchment: a 1 km square of 10 by 10 cells under a linear ground,
a 30 m aquifer with {toml}`model.K` = 1e-4 m/s, drained at the ground surface, one steady
month then a year of monthly recharge written as twelve values in
{toml}`model.recharge`. It needs no download and solves in a few seconds with MODFLOW 6.
`hmp explain <key>` says what any key of the file means, its unit, its form and its default.

`hmp run project.toml` prints one line per fact of the run:

```text
run      /home/you/demo/runs/demo
run_id   20c44b02-9e5f-4e05-9250-c0421340d808
status   completed
label    exploratory
reason   its parameters come from no calibration
started  2026-12-22T11:24:11+00:00
ended    2026-12-22T11:24:16+00:00
```

The label says how far to trust the run: `exploratory` here, because no calibration chose
the parameters. `hmp check project.toml` reads the file and says whether it holds together,
without computing anything, and `--inputs` also reads the data and builds the model without
solving it. `hmp config project.toml` prints it once its files are laid over
one another, with the file each key came from.

## What the run folder holds

```text
runs/demo/
├── config.toml        the project as the run played it
├── fields.zarr        the fields: head, water_table_depth, seepage_mask, budgets, mesh...
├── final_state.zarr   the last head, lake and stream stages, to start another run from
├── tables/            one Parquet file per table: timeseries, budgets, mass_balance...
├── figures/           the figures of [figures.draw], hydrograph.png and depth_in_august.png
├── profile.parquet    the time of each step of the run
├── provenance.json    the version, the inputs with their digests, the parent runs
├── outcome.json       the status, the dates, the error
├── README.md          the run in words
└── manifest.json      the seal, written last: one digest per file
```

A project with `[[export]]` blocks also has an `exports/` folder, see
{doc}`../guides/share/deliver-exports`.

These are open formats. `xugrid.open_zarr("runs/demo/fields.zarr")` and
`pandas.read_parquet("runs/demo/tables/timeseries.parquet")` read a run without HydroModPy.

Read the run back from the command line:

```bash
hmp status                        # every run of the project, the newest first
hmp show demo                     # the facts above
hmp show demo fields              # one row per field: name, unit, source, dimensions
hmp show demo water_table_depth   # the values of the last period, as statistics
hmp show demo discharge           # the series at the stations
hmp export demo --list            # everything the run can write to a file
hmp note demo "K too low in the north"   # a note, which hmp status and the report show
```

A note stays beside the run and changes none of its files, so the run is still the one that was
sealed. `hmp note demo` reads it, and `hmp note demo ""` removes it.

A run of the same file again computes nothing: the completed run with the same inputs is
given back. Edit the file, or add `--set model.K=2e-4`, and the new run takes the next
version of the name, `runs/demo_v2`. A run that failed keeps its folder with `outcome.json`
saying why, and `hmp run project.toml --resume` takes it again in the same folder.
`hmp stop demo` asks a running one to stop at its next step.

## From Python

The starter written as tables in Python. Run it in the `demo` folder after `hmp run`: the
inputs are the same, so it gives that run back.

```python
import hydromodpy as hmp

project = hmp.config.from_dict(
    {
        "run": {"name": "demo", "start": "2001-01-01", "end": "2001-12-31", "step": "1 month",
                "first_period": "steady"},
        "site": {"crs": "EPSG:2154", "synthetic": {
            "size": [1000, 1000], "cells": [10, 10], "shape": "linear",
            "base_elevation": 20, "right_to_left_amplitude": 5}},
        "model": {
            "thickness": "30 m",
            "K": "1e-4 m/s",
            "Sy": 0.05,
            "drain": True,
            "recharge": {"values": [1.0, 0.4, 0.9, 1.6, 0.2, 0.0, 0.1, 0.0, 0.5, 1.2, 1.4, 0.7],
                         "unit": "mm/day"},
        },
    },
    root=".",
)
run = hmp.run(project)                       # what `hmp run project.toml` does
print(run.name, run.status)
print(run.field("water_table_depth").isel(time=-1).values.round(2))
print(run.series("discharge").tail(3))
older = hmp.runs.open("runs/demo")          # a run made earlier
print(older.table("budgets").columns.tolist())
```

`hmp.config.from_dict(tables, root=".")` gives the same project `hmp.config.load(path)`
gives for a file, and `root` is the folder the relative paths and the `runs/` are read from.
`hmp.run(project)` plays it and gives the {class}`hydromodpy.Run`: `run.field(name)` is an
`xarray.DataArray`, `run.series(name)` a `pandas.Series`, `run.table(name)` a
`pandas.DataFrame`, `run.score(metric="nse")` one number.

To change the model by hand between two steps, see {doc}`../guides/build/run-step-by-step`.
