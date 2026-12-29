---
run: empty
---

# Add a boundary condition

A boundary of the Model is a small frozen dataclass of cells and values, held in
`model.boundaries`. A solver reads the classes it knows. For MODFLOW 6, the dict
`BOUNDARY_PACKAGES` of `hydromodpy/solvers/modflow6/packages.py` gives the writer of each class.

## Try it from a script

The script below adds a river along the middle of the strip of {doc}`add-a-solver`: it gives
water through its bed, and no more once the water table is under the bottom of the bed. It writes
one class, one writer and one line of the dict, then changes the Model by hand.

```python
import dataclasses
from typing import ClassVar

import numpy as np

import hydromodpy as hmp
from hydromodpy.solvers.modflow6 import packages


@dataclasses.dataclass(frozen=True)
class River:
    """A river over a bed, positive into the aquifer when it is higher than the water table."""

    per_period: ClassVar = ()  # nothing varies in time here, else the names of the fields

    cells: np.ndarray
    stage: float  # m
    bottom: float  # m, bottom of the bed
    conductance: float  # m2/s


def write_rivers(gwf, model, rows) -> None:
    """RIV: inflow = conductance * (stage - max(head of the cell, bottom)), m3/s."""
    import flopy

    data = [[0, int(c), r.stage, r.conductance, r.bottom] for r in rows for c in r.cells]
    flopy.mf6.ModflowGwfriv(gwf, stress_period_data=data)


packages.BOUNDARY_PACKAGES[River] = write_rivers  # one line in packages.py for good

project = hmp.config.from_dict(
    {
        "run": {"name": "river", "regime": "steady"},
        "site": {"crs": "EPSG:2154", "synthetic": {"size": [1000, 1000], "cells": [20, 20]}},
        "model": {
            "thickness": "30 m",
            "K": "1e-4 m/s",
            "recharge": "0.8 mm/day",
            "boundaries": {"west": {"value": "25 m"}, "east": {"value": "22 m"}},
        },
    }
)
prepared = hmp.prepare(project)
grid = prepared.model.grid
middle = np.flatnonzero(np.abs(grid.centres[:, 0] - np.median(grid.centres[:, 0])) < 26.0)
river = River(middle, stage=30.0, bottom=28.0, conductance=1e-4)
model = dataclasses.replace(prepared.model, boundaries=(*prepared.model.boundaries, river))
run = hmp.run(project, model=model)
budget = run.table("budgets")
print(budget[budget["term"] == "budget_river"])
```

The budget of the run has a new term `budget_river`, and the Model you changed is kept
in the run folder.

## Make it part of the library

Two files change. `GeneralHead`, the exchange with a far water body, is the example to copy.

1. In `hydromodpy/model/boundaries.py`, put the class beside `FixedHead`, `GeneralHead` and
   `Drain`, a key of its own in the options, and the rows it gives in `build_boundaries`. Add its
   line to `TRAITS`, which says when a project asks for it.
2. In `hydromodpy/solvers/modflow6/packages.py`, put the writer and its line of
   `BOUNDARY_PACKAGES`.

The class says the rest itself, and the other modules read it there:

| In the class | Meaning |
|---|---|
| `per_period` | the fields that hold one row per stress period. The mean start and the windows of a long run follow them |
| `traits` | the names of `TRAITS` it answers for. A solver that does not read the class refuses the project when it is read |
| `budget` | the field of its flux, one of `FIELDS` |

A class without `per_period`, or with a table of rows it leaves out, is refused before the solve.
A flux that no budget term describes yet needs its line in `FIELDS`, and in `COMPONENTS` of
`solvers/modflow_files.py` for the name MODFLOW gives it.

Each flow solver lists the classes it reads in `BOUNDARY_TYPES`, which is `BOUNDARY_PACKAGES` for
MODFLOW 6, and `solve` refuses a Model that holds another one. MODFLOW-NWT and Boussinesq read
`FixedHead` and `Drain` only. To make them read your class, give each a writer of its own and add
the class to its `BOUNDARY_TYPES`.

Then run `python -m tests.frozen.make`, which records the name of the new key, and compare the flux
with its law, as `tests/scenarios/test_general_head.py` and
`tests/architecture/test_boundary_plugin.py` do.
