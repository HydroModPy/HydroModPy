---
run: starter
---

# Change a forcing during a run

Some forcings depend on the state of the aquifer. A function of yours can set them before each
time step, from the head the step before ended with. This page shows the function, the names and
units it uses, what is recorded, and when a package of MODFLOW is enough instead.

It needs the MODFLOW 6 library, the default {toml}`solver.runner` = `"api"`, see
{doc}`choose-a-modflow-runner`.

## The function

The function takes one argument and returns a dict of the forcings of the next step, or `None`.
It runs in your process. This script runs in a folder made with `hmp init`:

```python
import hydromodpy as hmp
import numpy as np


def recharge_that_stops_at_the_ground(step):
    """No recharge where the water table stands less than 0.5 m under the ground."""
    depth = step.model.ground - step.head[0]
    return {"recharge": np.where(depth < 0.5, 0.0, step.model.recharge[step.period])}


project = hmp.config.load("project.toml")
run = hmp.run(project, forcing=recharge_that_stops_at_the_ground)
print(run.name, run.series("discharge").mean())
```

The argument is a {class}`hydromodpy.StepStart`:

| name | what it holds |
|---|---|
| `time` | seconds from the start of the run, at the start of the step |
| `dt` | length MODFLOW plans for the step, s. The adaptive time step may cut it |
| `period` | stress period, from 0 |
| `head` | head at the end of the step before, shape (layers, cells), m, read only. The starting head at the first step. NaN where a cell is inactive or dry |
| `lake_stages` | lake name to stage, m, empty without lakes |
| `model` | the `Model` of the run |

The keys of the dict it returns:

| key | value |
|---|---|
| `"recharge"` | m/s, one number or one value per cell |
| `"evaporation"` | m/s, the maximum rate of an evapotranspiration surface, same shapes |
| `"wells"` | dict of well name to m3/s, negative when it pumps |
| `"lake_runoff"` | dict of lake name to m3/s |
| `"lake_withdrawal"` | dict of lake name to m3/s, positive out of the lake |

What the function does not return takes the value of the `Model` for this period again. Nothing
is kept from one step to the next, so a function that needs a memory holds it itself, for
instance in a closure.

A name the `Model` does not have, a wrong shape, a value that is not finite or a negative
recharge, evaporation, runoff or withdrawal is refused before the step runs. So is the runoff of
a lake with an exposed band, because it already follows the stage. A run cut in windows with
{toml}`run.chunk` takes no function.

## Between two steps

The coupling is explicit. The function sees the head of the step before, so the forcing is one
step late. The step must stay short against the response of the aquifer. As an order of
magnitude, the water table moves by `R dt / Sy` over a step, so the lag matters when this is a
fair share of the head change your forcing depends on.

## What is recorded

The values the function set are written step by step in `applied_forcing.npz` of the run folder,
with the start and the length of each step. `hmp replay runs/demo` reads this file instead of
your function, and so does a transport played on the flow. A run with a function is never taken
for another one with the same inputs, because a function has no digest.

You can also replay a record on a project yourself:

```python
import hydromodpy as hmp
from hydromodpy.solvers.forcing import replay

project = hmp.config.load("project.toml")
again = hmp.run(project, forcing=replay("runs/demo/applied_forcing.npz"), force=True)
print(again.name)
```

The record refuses a time axis that is not the one it was made on.

## When a package of MODFLOW is enough

Prefer a package when MODFLOW solves the forcing with the heads inside the step. It is then
implicit, where the function is one step late.

- Evapotranspiration that falls with the depth of the water table is the EVT package. Its rate is
  the maximum at the surface and falls to zero at the extinction depth.
- A drain at the ground is the DRN package, {toml}`model.drain`.
- The runoff of the exposed band of a lake follows the stage at each step on its own.

A steady or cyclic start state is computed without the function, because it is the answer of a
spin-up and not of the step before.
