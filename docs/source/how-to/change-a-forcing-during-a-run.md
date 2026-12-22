# Change a forcing during a run

Some forcings depend on the state of the aquifer, and no package of MODFLOW solves them with the
heads. A function can set them at each time step, from the state the run ends with. This page
shows the function, its names and units, what happens between two steps, what is recorded, and
when a package of MODFLOW is enough instead.

## The function

The function takes one argument, a `StepStart`, and returns a dict of the forcings of the next
step, or `None`. It runs in your process, before each time step, and sees the head of the
previous step:

```python
import numpy as np
import hydromodpy as hmp


def recharge_that_stops_at_the_ground(step):
    """No recharge where the water table stands less than 0.5 m under the ground."""
    depth = step.model.ground - step.head[0]
    return {"recharge": np.where(depth < 0.5, 0.0, step.model.recharge[step.period])}


result = hmp.run_file("project.toml", forcing=recharge_that_stops_at_the_ground)
```

`step` holds `time` (s, start of the step), `dt` (s, the length MODFLOW plans, the adaptive time
step may cut it), `period` (from 0), `head` ((nlay, n) in m at the end of the previous step, the
starting head at the first one, read-only, NaN where a cell is inactive or dry), `lake_stages` (lake id
to stage in m, empty without lakes) and `model`, the Model of the run.

The keys of the returned dict, in SI:

| key | value |
| --- | --- |
| `"recharge"` | m/s, one number or one value per cell (n,) |
| `"evaporation"` | m/s, the maximum rate of an EVT surface, same shapes |
| `"wells"` | dict of well name to m3/s, negative pumps, like `Well` of the Model |
| `"lake_runoff"` | dict of lake id to m3/s |
| `"lake_withdrawal"` | dict of lake id to m3/s, positive out of the lake |

What the function does not return takes the value of the Model for this period again. There is
no memory from one step to the next: MODFLOW 6 holds a value in memory until the next period
block is read, so the Model value is written back at each step, and a function that wants a
state of its own holds it in a closure. `solve(..., forcing=f)`, `play(sim, on_step, forcing)`
and `hmp.run_file(..., forcing=f)` all take the function.

The function must name what the Model has. An unknown name, a wrong shape, a value that is not
finite, a well or a lake the Model has not are refused in your process, before the step runs. A column
with no active cell may hold NaN, because it receives nothing. The recharge, the evaporation and
the two lake flows are positive, as in the Model. Also refused are a forcing the Model has no package for (no recharge, no well, no lake), the runoff of a lake
with an exposed band (its runoff already follows the stage), the `mf6_runner = "subprocess"`
runner, and a lake forcing written as a TS6 time series, which MODFLOW 6 interpolates again at
each step and would erase. If the function raises, you see your own exception and the solver
process ends with the run.

## Between two steps

The coupling is explicit. The solver sends the head and the lake stages of the previous step
before each step, your function answers, and the values are written into the solver before the
step runs. The forcing therefore sees the head of the previous step, so it is one step late:
the aquifer answers to the forcing of the step before. The step must stay short against the
response of the aquifer. As an order of magnitude, the water table moves by `R dt / Sy` over a
step, so the lag matters when that is a fair share of the head change your forcing depends on,
here `Sy * 0.5 m / R` in seconds for the example above.

## What is recorded, and the replay

A run whose forcings were set by a function is recorded step by step in `applied_forcing.npz`
of the run folder, because a run that cannot be replayed is not reproducible. The file holds the
start of each step, the length MODFLOW planned, the length really solved after the cuts of the
adaptive time step, and the values the function set, under the names above. A run that fails or is
stopped keeps the record of the steps it did. `sim.applied_forcing` gives its path. The time your
function takes does not count in `solve_time_limit_s`.

`replay` takes the path of a record, from the current folder when it is relative, and returns a
forcing function that gives the recorded values back step after step. It
refuses when the start or the planned length of a step is not the recorded one, so a replay on
another time axis says so. A shorter run takes the steps it needs. A transport played on the flow (GWT, PRT) replays the record, so it
moves in the water the first run saw.

```python
import hydromodpy as hmp

result = hmp.run_file("project.toml", forcing=hmp.replay("runs/demo_mf6/applied_forcing.npz"))
```

## When a package of MODFLOW is enough

Prefer a package whenever MODFLOW solves the forcing with the heads inside the step, it is
implicit and exact where the function is explicit and one step late:

- evapotranspiration that falls with the depth of the water table: the EVT package, whose rate
  is the maximum at the surface and falls to zero at the extinction depth;
- the unsaturated zone between the ground and the water table: the UZF package (HydroModPy does
  not write it yet);
- a drain at the ground: the DRN package, which sheds the water above its elevation;
- the exposed band of a lake: `exposed_band_runoff`, whose runoff follows the stage at each step.

A run that finds a steady or a cyclic start state is played without the function: the start
state is the answer of a spin-up, not of the step before.
