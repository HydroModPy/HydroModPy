---
run: example-13
---

# Calibrate K on a stream network

In a steady state, how far up the valleys the streams reach depends on K / R, the hydraulic
conductivity over the recharge. The recharge is known, so the mapped stream network gives K,
and the storage plays no part. Example 13 of the repository fits exactly that on the Nançon
catchment, then fits Sy on the gauged discharge. This page walks through it.

The mapped streams are a target. They score the model and never enter it as an input.

## The file

From the folder of example 13, `examples/projects/13_calibration_on_the_streams_then_the_discharge/`:

```toml
[run]
mode = "calibration"

[calibration]
name = "nancon_calibration"
max_budget_error = 1.0

[calibration.parameters.K]
bounds = ["1e-6 m/s", "1e-3 m/s"]
scale = "log"

[calibration.targets.streams]
observed = "data.hydrography"
metric = "distance_gap"

# K, alone on the streams, in a steady state under the mean recharge. The gap between the
# simulated and the mapped streams has a sign, so a bisection finds where it is zero.
[[calibration.phases]]
name = "conductivity"
parameters = ["K"]
targets = ["streams"]
regime = "steady"
method = "bisection"
```

- {toml}`run.mode` = `"calibration"` makes `hmp run` play the search. A file made by `hmp init` says
  `"simulation"`, so change the line there.
- `[calibration.parameters.<name>]` declares one unknown: its {toml}`bounds|calibration.parameters.K.bounds`, the
  {toml}`scale|calibration.parameters.K.scale` of the search (`"log"` for a conductivity), and the {toml}`key|calibration.parameters.K.key` of the project
  it writes. Both can be left out for a quantity named as below.
- `[calibration.targets.<name>]` declares what is compared: {toml}`observed|calibration.targets.streams.observed` names a record
  of `[data]` (`"data.hydrography"` for the mapped streams, `"data.discharge"` for the gauge),
  and {toml}`metric|calibration.targets.streams.metric` says how a miss is counted, a name of the metrics
  (`distance_gap`, `distance_mean`, `nse_log`, ...). A series target adds
  {toml}`stations|calibration.targets.streams.stations`, {toml}`period|calibration.targets.streams.period` and {toml}`check_period|calibration.targets.streams.check_period`, the days scored but not fitted.
- `[[calibration.phases]]` is one step of the search: the {toml}`parameters|calibration.phases.parameters` it moves, the
  {toml}`targets|calibration.phases.targets` it scores (a list, or a table of weights), its {toml}`regime|calibration.phases.regime`, its
  {toml}`method|calibration.phases.method` and its {toml}`max_trials|calibration.phases.max_trials`. {toml}`after|calibration.phases.after` names the phase that must end
  first, and the values a phase finds are kept for the next ones unless
  {toml}`keep_fixed|calibration.phases.keep_fixed` is false. {doc}`write-calibration-phases` shows more shapes.

Without `phases`, every parameter is fitted together on every target.

## Name what you fit

A parameter named like a quantity of your project needs its bounds and nothing else: `K`, `Sy`,
`thickness`, or `capacity` for the water a soil holds (the *réserve utile*). This command lists the
ones of a project, with what each one is worth now:

```bash
hmp explain calibration.parameters --project project.toml
```

HydroModPy never guesses. Two lakes have two `bed_leakance`, so that name alone is refused, and the
refusal gives the two keys. Choose your own name then, and write the key:

```toml
[calibration.parameters.pond_leakance]
key = "model.lakes.pond.bed_leakance"
bounds = ["1e-8 1/s", "1e-5 1/s"]
```

A map or zones are never replaced by one value either. Fit the number that moves them whole and
keeps their pattern: `model.K.factor`, a ratio, for a map or zones of K, `model.soil.capacity.mean`
for a map of the soil capacity, `model.thickness.scale` for a map of the thickness. One zone is
`model.K.values.<zone>`.

## Check it, then run it

```bash
hmp check project.toml             # what each phase looks for, nothing is solved
hmp check project.toml --inputs    # reads every input and prepares every phase too
hmp run project.toml               # a few minutes
```

{toml}`run.mode` = `"calibration"` makes `hmp run` search. To solve the model once with the values
of `[model]`, keep the calibration in a file of its own, which starts with `base = "project.toml"`,
or change the mode for one command with `--set run.mode=simulation`.

{toml}`calibration.parallel` says how many trials are played at once. A session that stopped goes on with the same command. `hmp stop <session>` asks it to stop
at its next trial.

## Play the search from several starts

A method such as `scipy_nelder_mead`, `cma_es` or `scipy_de` goes down the cost and stops in the
minimum it falls into. There may be another one. {toml}`calibration.starts` plays the whole search
again from other places:

```toml
[calibration]
method = "scipy_nelder_mead"
max_trials = 40
starts = 5
```

This makes 200 trials at most, and `hmp check project.toml --inputs` gives that total. The first
start is the one of the project, and the others are spread over the bounds. The best one is the
answer. The report has one row per start, and it warns when two starts ended by their own rule at
a cost as low and at different values. The measurements then do not choose between the two, so
give both, or add a target that tells them apart.

A grid, a `lhs`, a `bisection` or a chain has no start, so a calibration with such a method refuses
the key. With phases, {toml}`calibration.starts` holds for the phases that have a start, and the
others play once. A phase may have its own {toml}`starts|calibration.phases.starts`.

## Read the result

`sessions/nancon_calibration/` holds the session: `session.json` for a program, `trials.jsonl`
with one line per trial, `series/` with the simulated values beside the observed ones,
`found/<phase>.toml` with the values each phase found, and `report.md` saying in words what
was found, how sure it is, and which parameters were not fitted. The best trial is kept as a
run under `runs/`, and `hmp promote nancon_calibration 3 --phase storage` makes a run of
another trial.

```bash
hmp report sessions/nancon_calibration        # one HTML page with the figures
hmp show nancon_calibration                   # the facts of the best trial
```

On this catchment K comes out near 9e-5 m/s, with an interval of almost one order of
magnitude: the streams of the map are placed to about 300 m on cells of this size. Sy comes
out near 0.03. The methods a phase can run are listed in
{doc}`../../reference/calibration-methods` (`bisection`, `grid`, `lhs`, `lhs_zoom`,
`random_search`, `scipy_nelder_mead`, `scipy_de`, `cma_es`, `optuna`, ...), and the keys of
the sections on {doc}`../../reference/parameters/index`.

## From Python

The same calibration from a script, on the file above:

```python
import hydromodpy as hmp

project = hmp.config.load("project.toml")
session = hmp.run(project)                                  # what `hmp run` plays
print(session.status, session.document["best"]["values"])

session = hmp.calibrate(project, until="conductivity")      # one phase only
```

`hmp.calibrate` takes the same project and what a script may change: `until` ends after one phase,
and the phases that came before are read back from the session. {doc}`write-calibration-phases` shows
the same sections in a dict.
