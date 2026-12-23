---
run: empty
---

# Add a boundary condition

A boundary of the Model is a small frozen dataclass of cells and values, held in
`model.boundaries`. A solver reads the classes it knows. For MODFLOW 6, the dict
`BOUNDARY_PACKAGES` of `hydromodpy/solvers/modflow6/packages.py` gives the writer of each class.

## Try it from a script

The script below adds a general head boundary along the middle of the strip of
{doc}`add-a-solver`. It writes one class, one writer and one line of the dict, then changes the
Model by hand.

```python
import dataclasses

import numpy as np

import hydromodpy as hmp
from hydromodpy.solvers.modflow6 import packages


@dataclasses.dataclass(frozen=True)
class GeneralHead:
    """An exchange with a far water body, positive into the aquifer when it is higher."""

    cells: np.ndarray
    head: float  # m
    conductance: float  # m2/s


def write_general_heads(gwf, model, rows) -> None:
    """GHB: inflow = conductance * (head of the water body - head of the cell), m3/s."""
    import flopy

    data = [[0, int(c), row.head, row.conductance] for row in rows for c in row.cells]
    flopy.mf6.ModflowGwfghb(gwf, stress_period_data=data)


packages.BOUNDARY_PACKAGES[GeneralHead] = write_general_heads  # one line in packages.py for good

project = hmp.config.from_dict(
    {
        "run": {"name": "far", "regime": "steady"},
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
far = GeneralHead(middle, head=30.0, conductance=1e-4)
model = dataclasses.replace(prepared.model, boundaries=(*prepared.model.boundaries, far))
run = hmp.run(project, model=model)
budget = run.table("budgets")
print(budget[budget["term"] == "budget_general_head"])
```

The budget of the run has a new term `budget_general_head`, and the Model you changed is kept
in the run folder.

## Make it part of the library

1. Put the class in `hydromodpy/model/boundaries.py`, beside `FixedHead` and `Drain`.
2. Put the writer in `solvers/modflow6/packages.py` and add its line to `BOUNDARY_PACKAGES`.
3. So that a project file can write it, give it an options class in `model/boundaries.py` and
   make `build_boundaries` turn it into rows.

Only MODFLOW 6 writes this class. Each flow solver lists the classes it reads in
`BOUNDARY_TYPES`, which is `BOUNDARY_PACKAGES` for MODFLOW 6, and `solve` refuses a Model that holds
another one. MODFLOW-NWT and Boussinesq read `FixedHead` and `Drain` only. A solver that reads
your class needs a writer of its own and the class in its `BOUNDARY_TYPES`.

`tests/architecture/test_boundary_plugin.py` plays this addition and checks the flux against
the law `Q = C (h_far - h)`. Keep a check of that kind for your boundary.
