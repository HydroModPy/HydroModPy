---
run: empty
---

# Add a calibration method

A method is a generator that proposes points with `yield` and gets their trials back at the
same place. It knows nothing of the model, the disk or the processes. The docstring of
`hydromodpy/calibration/method.py` gives the rules.

`search` takes the method itself, so you can try it on any cost function before it touches
a model. The one below plays rounds of random points in a box that halves around the best
point.

```python
"""A search of your own: rounds of random points, each in a box half as wide around the best one."""

import numpy as np

from hydromodpy.calibration import Method, Parameter, search
from hydromodpy.options import Options


class ShrinkOptions(Options):
    """A shrinking box."""

    points: int = 10  # trials in one round


def shrinking(space, options, rng, budget):
    low, high = space.low, space.high
    best = None
    while True:  # BudgetSpent ends it, and the best trial is the answer
        trials = yield rng.uniform(low, high, (options.points, space.size))
        best = min([*trials, best] if best else trials, key=lambda t: t.cost)
        half = (high - low) / 4
        low = np.maximum(space.low, best.point - half)
        high = np.minimum(space.high, best.point + half)


SHRINKING = Method(shrinking, ShrinkOptions)


def cost(values):
    return float(np.hypot(np.log10(values["K"] / 3e-5), (values["Sy"] - 0.12) / 0.1))


space = {"K": Parameter(1e-6, 1e-3, scale="log"), "Sy": Parameter(0.01, 0.3)}
found = search(cost, space, method=SHRINKING, max_trials=60, seed=3, points=12)
print(found.best.values, round(found.best.cost, 3), len(found.trials))
```

A method stops by itself, or it lets the budget end it: past `max_trials` the next `yield`
raises `BudgetSpent`, and the best trial is the answer. Draw every random number from `rng`,
so that a seed gives the same points again, however many trials run at once. A failed trial
comes back with `trial.failed`, and its cost is very large.

## Make it a name

1. Put the function and its `Options` in a file of `hydromodpy/calibration/methods/`, with a
   `METHODS` dict at the end of the file.
2. Add the `METHODS` of the file to the line of `methods/__init__.py`.
3. A project now writes `method = { name = "shrinking", points = 12 }` in `[calibration]`.

`tests/ports/test_optimizer.py` plays every name of `METHODS` on a small bowl with a known
bottom. It asks that the method get near the bottom, repeat itself with the same seed, and
refuse an option it does not have. The methods of the library are on
{doc}`../reference/calibration-methods`.

A package of your own declares a `Method` as an entry point of
`hydromodpy.calibration.optimizer`. A new kind of target, what a trial is compared with,
is a `Kind` in `calibration/targets.py`, with the group `hydromodpy.calibration.evaluator`.
`tests/ports/outside_calibration.py` shows one of each.

## Let a calibration look for another quantity

Add `fit` to the line of the key, in its options class: `fit = "log"` for a quantity that spans
powers of ten, `fit = "linear"` for the others. `words`, on the same line, holds the other names
people give it. Its short name, its scale, `hmp explain calibration.parameters` and the refusals
follow from this line. `hydromodpy/config/quantities.py` reads it.
