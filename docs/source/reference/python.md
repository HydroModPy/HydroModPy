---
run: empty
---

# Python API

```python
import hydromodpy as hmp
```

These are the names of the facade. A name is loaded at first use, so the import stays fast.

## A project

`hmp.config` reads a project file or takes its tables written in Python.

```{eval-rst}
.. autofunction:: hydromodpy.config.load
.. autofunction:: hydromodpy.config.from_dict
```

## Running

`hmp.run` plays the project as `hmp run` does: {toml}`run.mode` says what is done, and a table
{toml}`sites` repeats it on each catchment. The other functions do one thing each, whatever the mode.

```{eval-rst}
.. autofunction:: hydromodpy.run
.. autofunction:: hydromodpy.prepare
.. autofunction:: hydromodpy.spinup
.. autofunction:: hydromodpy.replay
.. autofunction:: hydromodpy.calibrate
.. autofunction:: hydromodpy.campaign.run_project
```

## Reading results

`hmp.runs` finds and opens the runs of a project, `hmp.figures` draws them and
{func}`hydromodpy.report` writes one HTML page. The figures are listed in {doc}`figures`.

```{eval-rst}
.. autofunction:: hydromodpy.runs.open
.. autofunction:: hydromodpy.runs.find
.. autofunction:: hydromodpy.runs.query
.. autofunction:: hydromodpy.runs.note
.. autoclass:: hydromodpy.Run
   :members:
.. autofunction:: hydromodpy.report
```

## The model and the solvers

A `Model` is what every solver reads: a frozen dataclass in SI units with read-only arrays.
Change it with `dataclasses.replace`.

```{eval-rst}
.. autoclass:: hydromodpy.Model
.. autoclass:: hydromodpy.Grid
.. autofunction:: hydromodpy.build
.. autofunction:: hydromodpy.changed
.. autofunction:: hydromodpy.solve
.. autofunction:: hydromodpy.read
.. autofunction:: hydromodpy.check
.. autoclass:: hydromodpy.Sim
.. autoclass:: hydromodpy.StepView
.. autoclass:: hydromodpy.StepStart
.. autoclass:: hydromodpy.MemoryStore
.. autoclass:: hydromodpy.TimeAxis
.. autofunction:: hydromodpy.axis
.. autofunction:: hydromodpy.to_si
```

## What bounds a run

```{eval-rst}
.. autoclass:: hydromodpy.Call
.. autoclass:: hydromodpy.Clock
```

## Many catchments and calibration

`hmp.sites` reads a table of sites, `hmp.campaign` plays a project on each of them, and
`hmp.calibration` holds the search and its sessions.

```{eval-rst}
.. autofunction:: hydromodpy.sites.read
.. autofunction:: hydromodpy.sites.from_hubeau
.. autofunction:: hydromodpy.campaign.run
.. autofunction:: hydromodpy.campaign.calibrate
```

## Registries

Each is a dict from a name to what it names.

| Name | Listed in |
|---|---|
| `hmp.SOLVERS`, `hmp.TRANSPORTS` | {doc}`solvers` |
| `hmp.FIELDS`, `hmp.TABLES` | {doc}`outputs` |
| `hmp.METRICS` | {doc}`calibration-methods` |

`hmp.__version__` is the version installed.
