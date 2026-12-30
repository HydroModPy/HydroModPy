---
run: starter
---

# Follow a run

A long run says what it does. The terminal shows its steps while they go, and a file keeps them
for later.

## In the terminal

`hmp run` draws one line per step, with its time. A bar shows
how far a loop is when its length is known: the periods of the solve, the trials of a
calibration, the catchments of a campaign, the megabytes of a download.

```text
run nancon_intermittence_mf6
 ✓ site        nancon, 64.6 km2                                            15 s
 ✓ data        runoff, recharge, discharge, dem, hydrography              0.1 s
 ✓ mesh        cells: 27004                                               0.1 s
 ✓ model       periods: 36, layers: 1                                     1.1 s
 ✓ build       modflow6                                                   3.2 s
 ⠸ solve       ━━━━━━━───────────────── 11 of 36 periods        15 s, 35 s left
```

A yellow line that starts with `!` is a warning about your project. Read it, the run goes on.

| Option | What you see |
|---|---|
| none | the lines above, then the result |
| `-v` | every line of the log, and nothing is drawn |
| `-q` | the errors only |

These lines go to the standard error and the result to the standard output, so
`hmp run project.toml -o json > run.json` writes a clean file. In a pipe, a cluster job or a
notebook there is no terminal to draw on, and each event is one plain line. Set `NO_COLOR=1` to
draw without colours.

## What a run warns about

A solver can converge and close its balance on a model that is not the one you meant. A warning
names the key to change, and it is said once, even when every trial of a calibration meets it.

| Where | A warning says when |
|---|---|
| Site | a DEM declared conditioned still has pits, a breach goes deeper than `max_depth`, the basin of the mesh is not the catchment of the site |
| Aquifer | some cells are far thicker than the others, groups of cells touch no other, `Kv` is above `K` or `K_over_Kv` is unusual, a transient run takes the assumed `Sy`, or `Ss` on several layers |
| Boundaries | a well is on a fixed head or gets less water than it asks for, one drain conductance serves cells of unequal area, a wall holds nothing back or stops just before the edge |
| Recharge | a negative recharge leaves by an extinction depth that nobody wrote |
| Streams | a bed climbs downstream, a stream ends just before a lake or in a lake with no name |
| Lakes | two lakes share cells, the abacus and the mesh do not have the same bottom, `min_thickness` moves the bed, a steady first period replaces `initial_stage`, outlets send the water round |
| Calibration | the discharge has no runoff or no catchment, two stations are in one cell, a station is loaded twice, mapped streams are left out of the comparison |

Each limit is a key of the table it belongs to, such as `[site.descent] basin_mismatch` or
`[solver] pumped_share`, with its default in {doc}`../../reference/index`.

## The log of a run

Every run writes `logs/run.log` in its folder, from a terminal or from a script. It holds the
steps with their dates, the warnings, the error of a failed run with the last lines of the
solver, and what an external program printed.

```bash
less runs/demo/logs/run.log
```

A run played again with `--resume` starts a new log, and the former one goes to
`attempts/<k>/logs/`. A calibration has its own log in `sessions/<name>/logs/run.log`. The log is
not sealed, because the exports and the figures of a completed run add their lines to it.

## The cases of a campaign

The cases of a campaign run together, so the terminal shows one bar and the step each running
case is at. Everything a case prints, a `print` of your own function included, goes to
`.hmp/campaign/<campaign>/<case>.log`. Read this file first when a case fails.

## In a script

A script draws nothing unless you ask for it with `show`:

```python
import hydromodpy as hmp

project = hmp.config.load("project.toml")
run = hmp.run(project, show=True)
```

Without `show`, a warning is a plain Python warning. `hmp.calibrate` takes the same argument.

To do something else with what a run says, give the call a function that takes one
`Event`. It returns `True` when somebody reads the event now, and `False` otherwise:

```python
import dataclasses

steps = []


def keep(event):
    if event.kind == "end":
        steps.append(event.step)
    return False


call = dataclasses.replace(hmp.Call.local(project.root), listeners=(keep,))
run = hmp.run(project, call, force=True)
print(steps)
```
