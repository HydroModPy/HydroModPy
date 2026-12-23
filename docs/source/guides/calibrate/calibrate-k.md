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

- `[calibration.parameters.<name>]` declares one unknown: its {toml}`bounds|calibration.parameters.K.bounds`, the
  {toml}`scale|calibration.parameters.K.scale` of the search (`"log"` for a conductivity), and the {toml}`key|calibration.parameters.K.key` of the project
  it writes. Unset, the key is `model.<name>`, so `K` writes {toml}`model.K`.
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

## Check it, then run it

```bash
hmp calibrate project.toml --list-phases    # what each phase looks for, nothing is solved
hmp calibrate project.toml --dry-run        # prepares every phase, solves nothing
hmp calibrate project.toml --parallel 4     # a few minutes
```

A session that stopped goes on with the same command. `hmp stop <session>` asks it to stop
at its next trial.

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
session = hmp.calibrate(project, until="conductivity")
print(session.status, session.document["best"]["values"])
```

`hmp.calibrate` takes the same project; `until` ends after one phase, and the phases that
came before are read back from the session. {doc}`write-calibration-phases` shows
the same sections in a dict.
