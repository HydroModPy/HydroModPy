---
run: empty
run-save: toy_darcy.py
---

# Add a solver

A flow solver is a module with nine names and three functions. It can stay a file next to your
script while you work on it, because `hmp.solve` accepts a module where it accepts a name.
The docstring of `hydromodpy/solvers/__init__.py` states the whole contract.

## Write it next to your script

The solver below solves the steady Darcy equation on the faces of the mesh, with one layer,
fixed heads and recharge. Save it as `toy_darcy.py`.

```python
"""A Darcy solver on the faces of the mesh: one layer, fixed heads, one steady state a period."""

from __future__ import annotations

from typing import Literal

import numpy as np
from pydantic import Field

from hydromodpy.model.boundaries import FixedHead
from hydromodpy.model.column import centre_column
from hydromodpy.options import Options as OptionsBase
from hydromodpy.solvers import Sim
from hydromodpy.time import ends_epoch_s
from hydromodpy.solvers.transport import Duration

KIND = "flow"
REQUIRES = ()
SUPPORTS = frozenset({"properties", "recharge", "west", "east", "head_rule"})
BOUNDARY_TYPES = (FixedHead,)
MESHES = frozenset({"regular"})
COLUMN = centre_column
MUTABLE = frozenset()
WRITES = ("head",)
BINARIES = ()  # it runs no program


class Options(OptionsBase):
    """[solver] with name = "toy_darcy": a teaching solver."""

    name: Literal["toy_darcy"] = "toy_darcy"
    time_limit: Duration | None = Field(None, gt=0, description="Solve time limit.")


def build(model, options, call, upstream=()) -> Sim:
    return Sim(model, options, call, solver=__name__, native={})


def run(sim: Sim, on_step=None) -> Sim:
    from scipy.sparse import coo_matrix, identity
    from scipy.sparse.linalg import spsolve

    model, grid = sim.model, sim.model.grid
    a, b = grid.face_cells.T
    length, distance = face_geometry(grid)
    k = 2.0 / (1.0 / model.K[0, a] + 1.0 / model.K[0, b])
    conductance = k * model.column.thickness[0, a] * length / distance  # m2/s
    n = grid.n_cells
    rows = np.r_[a, b, a, b]
    cols = np.r_[a, b, b, a]
    values = np.r_[conductance, conductance, -conductance, -conductance]
    matrix = coo_matrix((values, (rows, cols)), (n, n)).tocsr()
    fixed = np.zeros(n, dtype=bool)
    held = np.zeros(n)
    for boundary in model.boundaries:
        if isinstance(boundary, FixedHead):
            fixed[boundary.cells] = True
            held[boundary.cells] = boundary.head[0]
    free = ~fixed
    inner = matrix[free][:, free].tocsc()
    given = matrix[free][:, fixed] @ held[fixed]
    heads = []
    for recharge in model.recharge:  # m/s, one row per period
        head = held.copy()
        head[free] = spsolve(inner, (recharge * grid.area)[free] - given)
        heads.append(head)
    sim.native["head"] = np.array(heads)
    return sim


def face_geometry(grid):
    """The length of each shared face and the distance between its two cell centres [m]."""
    from hydromodpy.grid import geometry

    geo = geometry(grid)
    shared = geo.edge_cells[:, 1] >= 0
    pairs = geo.edge_cells[shared]
    step = grid.centres[pairs[:, 0]] - grid.centres[pairs[:, 1]]
    return geo.edge_length[shared], np.hypot(*step.T)


def read(sim: Sim, store, keep=None) -> None:
    time = sim.model.time
    ends = ends_epoch_s(time)
    first = time.start.astype("datetime64[s]").astype(np.int64)
    bounds = np.column_stack([np.r_[first, ends[:-1]], ends])
    store.write_time(ends, bounds, time.steady.astype(np.int8), dated=time.dated)
    store.write_field("head", sim.native["head"][:, None, :])  # (time, layer, cell)
```

The names say what the module does, so the library refuses a project it cannot read before
any solve.

| Name | Meaning |
|---|---|
| `KIND` | `"flow"`, or `"transport"` for a solute or particles |
| `REQUIRES` | what a transport needs of its flow, empty for a flow |
| `SUPPORTS` | the parts of a project the solver reads, anything else is refused |
| `BOUNDARY_TYPES` | the classes of `model.boundaries` a flow reads, anything else is refused |
| `MESHES` | the mesh engines it reads |
| `COLUMN` | the rule that places the layers of the Model |
| `MUTABLE` | the Model fields a rerun may change, empty when there is no rerun |
| `WRITES` | the names of fields, series and tables it writes |
| `Options` | its `[solver]` table, with the `name` that picks it |

`build` prepares a `Sim`, `run` solves it and `read` gives the results to a store. The run
folder, the derived fields and the figures come from the store, so a solver writes no file of
its own.

Then check it against the contract and against a solver of the library, on the same Model:

```python
import numpy as np

import hydromodpy as hmp
import toy_darcy

project = hmp.config.from_dict(
    {
        "run": {"name": "strip", "regime": "steady"},
        "site": {"crs": "EPSG:2154", "synthetic": {"size": [1000, 1000], "cells": [20, 20]}},
        "model": {
            "thickness": "30 m",
            "K": "1e-4 m/s",
            "recharge": "0.8 mm/day",
            "boundaries": {"west": {"value": "25 m"}, "east": {"value": "22 m"}},
        },
    }
)
print(hmp.check(toy_darcy))  # [] when the contract is complete

prepared = hmp.prepare(project)
heads = []
for solver, options in (
    (toy_darcy, toy_darcy.Options()),
    ("modflow6", hmp.SOLVERS["modflow6"].Options()),
):
    sim = hmp.solve(prepared.model, solver, options, prepared.call)
    store = hmp.MemoryStore()
    hmp.read(sim, store)
    heads.append(np.asarray(store.fields["head"])[-1, 0])
print(np.abs(heads[0] - heads[1]).max())  # 0.00024 m
```

## Make it a solver of the library

1. Move the file to `hydromodpy/solvers/toy_darcy.py`. A solver of several files takes a folder,
   with `flow.py` for the flow and `solute.py` or `particles.py` for a transport that follows it.
2. In `solvers/__init__.py`, import it with the other solvers at the end and give it a line in
   `SOLVERS`: `"toy_darcy": toy_darcy`. A transport goes in `TRANSPORTS`.
3. Run the port tests: `python -m pytest tests/ports/test_solvers.py tests/architecture -q`.

A project then picks it with `[solver]` and `name = "toy_darcy"`, and gives an ordinary run.

The port tests play the same checks on every name of `SOLVERS`. They ask for `BINARIES`, the
programs the solver runs (empty here), and for `time_limit` in the options. One of them plays
a small project that has a drain, with a time limit of one nanosecond, and expects the refusal
`E402`. A solver that does not read a drain needs its own project in that test, as the linear
reservoir has, and a solver that runs for long has to honour the limit and the stop flag of
the call.

A package of your own needs no change in the library. It declares the module as an entry point
of the group `hydromodpy.solver`, as {doc}`add-an-export` shows for a format.

A solver is checked against exact solutions too: {doc}`add-a-validation-case`.
