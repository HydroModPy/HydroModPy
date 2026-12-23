---
run: example-04-run
---

# Add a metric

A metric scores a simulated series against an observed one. There is no class to write: the
function and one line of `METRICS`, both in `hydromodpy/scoring.py`.

To try one first, pass the function itself to `Run.score`. Nothing is registered.

```python
import numpy as np

import hydromodpy as hmp


def low_flow_bias(sim, obs):
    """Mean error of the simulated values on the days the observed flow is low."""
    low = obs <= np.quantile(obs, 0.1)
    return float(np.mean(sim[low] - obs[low]) / np.mean(obs[low]))


run = hmp.runs.open("runs/nancon_intermittence_mf6")
print(run.score(metric=low_flow_bias))
```

The run of {doc}`../start/example-04` gives 0.27: the simulated flow is 27 % too high
when the gauge is low.

## Make it a name

1. Write the function in `scoring.py`, beside the other ones. `align` drops the dates that
   one series lacks, and the function gives `nan` when it has nothing to score.

   ```text
   def low_flow_bias(sim, obs) -> float:
       """Mean error on the values the observed flow is low, over their observed mean."""
       s, o = align(sim, obs)
       if s.size == 0:
           return float("nan")
       low = o <= np.quantile(o, 0.1)
       mean = float(o[low].mean())
       return float(np.mean(s[low] - o[low]) / mean) if mean > 0.0 else float("nan")
   ```

2. Add its row to `METRICS`, with the direction that is good (`"max"`, `"min"`, `"zero"` or
   `"one"`) and one sentence.

   ```text
   "low_flow_bias": _metric(low_flow_bias, "zero",
       "Relative error on the lowest tenth of the observed values.",
       trial=True, run=True, run_rank=12),
   ```

   `trial=True` lets a calibration use it. `run=True` also writes it in the table `metrics` of
   every new run, at the rank `run_rank`.

3. The name now works everywhere a metric is read: `run.score(metric="low_flow_bias")`,
   `metric = "low_flow_bias"` in a `[calibration]` target, and the tables of the docs.

`tests/unit/test_scoring.py` holds the list of the metrics with their direction and flags.
It fails until you add your row to it, with the values of a small case you computed by hand.
The metrics of the library are on {doc}`../reference/calibration-methods`.
