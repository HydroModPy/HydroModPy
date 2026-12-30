---
run: example-13
run-save: refine.toml
---

# Write calibration phases

A calibration runs as one or more phases. A phase says which parameters it moves, which targets it
compares, in which flow regime and by which method. Without `[[calibration.phases]]`, every
parameter is fitted together on every target. The page on
{doc}`calibrating K on a stream network <calibrate-k>` shows the sections of
`[calibration]` one by one, and the blocks below lay over the project of example 13.

## The rules

The phases play in their order. A parameter that a phase does not list holds the value an earlier
phase found for it, unless that phase wrote {toml}`calibration.phases.keep_fixed` = false, or the
value of the project when no phase fitted it. A phase that waits for another one names it with
{toml}`calibration.phases.after` and starts only if it ended by its own rule.

Unless you write a {toml}`calibration.method`, one parameter against `distance_gap` or
`mean_gap` targets, whose misfit has a sign, is found by bisection, and anything else by
Nelder-Mead. A phase takes its own
{toml}`calibration.phases.method`, {toml}`calibration.phases.max_trials`, bounds, days and keys of
the project. {toml}`calibration.phases.regime` = `"steady"` solves one steady state under the mean
forcing. {toml}`calibration.phases.period` sets the days compared, which leaves a spin-up out of the
score, and {toml}`calibration.phases.check_period` days that are scored beside and never fitted.
Only a series target is scored on those days, so a `check_period` that no series target reads is
refused.

## Refine after the two stages

Example 13 fits K on the streams, then Sy on the discharge. A third phase can move both again
around what they found. A phase list is merged by name, so this overlay adds a phase to the two of
the file:

```toml
[[calibration.phases]]
name = "refine"
after = "storage"
parameters = ["K", "Sy"]
targets = ["discharge"]
bounds = { K = ["5e-5 m/s", "2e-4 m/s"], Sy = [0.01, 0.08] }
max_trials = 40
```

Write the bounds of a phase inside the ones of `[calibration.parameters.<name>]`. They replace
them for this phase, and wider ones are refused.

## Fit everything at once

Removing the phases gives one search of both parameters on both targets. `unset` takes a key of
the files below away:

```toml
unset = ["calibration.phases"]

[calibration]
method = "cma_es"
max_trials = 120
```

`cma_es` needs the `calibration` extra.

## Weigh two targets

A phase lists its targets, or gives each a weight. The weights are normalized to sum to one. With
several targets, each misfit in a unit is divided by the accuracy of its record, so a discharge and
a distance can be added.

```toml
[[calibration.phases]]
name = "storage"
targets = { discharge = 0.8, streams = 0.2 }
```

## A well that dries in a trial

With {toml}`solver.newton` = false, a dry cell has no head. A trial with a high K may then dry the
cell of a well in summer, and its score would come from the wet months alone, which are often the
easy ones. {toml}`calibration.targets.<name>.min_samples` gives the fewest observations of each
station that must have a value of the model. A trial with fewer fails, and the search goes on.

```toml
[calibration.targets.wells]
observed = "data.groundwater_level"
metric = "rmse"
min_samples = 20
```

It is 1 by default. The session warns when its answer leaves observations out, and the column
`n_samples` of the table `metrics` of a run counts the ones that were compared. With Newton, the
default of MODFLOW 6, a dry cell keeps a head and no observation is lost.

## The soil before the aquifer

A target with `metric = "mean_gap"` compares the mean water that leaves the soil, recharge and
runoff, with the mean discharge of a gauge. Both are taken on the delineated catchment, and the
runoff counts also when streams or lakes route it. Only the calendar years the gauge covers on 90 %
of their days count, and a steady first period is left out. The target reads the model and needs no
solve, so a first phase on it can fit a parameter of {toml}`model.soil` before the phases that
solve the flow. {doc}`calibrate-the-soil-capacity` gives a whole file and how to read its answer.

## Run and check

```bash
hmp check project.toml --overlay refine.toml
hmp check project.toml --overlay refine.toml --inputs
hmp run project.toml --overlay refine.toml
```

With {toml}`run.mode` = `"calibration"`, `hmp check` shows what each phase moves, compares and runs,
with the source of each record and of the recharge.
`--inputs` also reads the data and builds the mesh, and solves nothing.
{toml}`calibration.last_phase` ends after one phase, and the phases before it are read back from
the session. The report of a phase in `sessions/<name>/report.md` gives the
width of each value found. It says which values the search could not tell apart, and it never
moves the value. Its method is in {doc}`../../theory/downslope-distance`.

## From Python

The same calibration, with an overlay or with tables. `hmp.config.load` reads a file, and
`hmp.config.from_dict(tables, root=".")` reads dictionaries with the keys of the file.

```python
import hydromodpy as hmp

project = hmp.config.load("project.toml", overlays=("refine.toml",))
session = hmp.calibrate(project, until="conductivity")
print(session.status, session.values)          # SI
print(session.table())                         # as the project writes each key
```
