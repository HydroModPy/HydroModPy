# Validation cases

Each case is a problem with an exact solution. It is written once, and the grid plays it on every
solver and mesh its limits name: MODFLOW 6 on squares, triangles and Voronoi cells, MODFLOW-NWT on
squares, Boussinesq on triangles with its two engines, the linear reservoir on one cell.

```bash
python -m validation_cases.run_cases                                   # every case
python -m validation_cases.run_cases --case dupuit_fixed_head_1d       # one case, every solver
python -m validation_cases.run_cases --label modflow6 --jobs 8         # one solver, eight at a time
python -m validation_cases.run_cases --jobs 8 --write                  # and update results.json
```

The exit code is 1 when a case fails. A solver this machine lacks is skipped and named. The PETSc
engine needs `petsc4py`, which is on conda-forge for Linux.

## What fails a case

A case is played at its cell size h, then at h / 2. It fails when an error at h is over its limit,
when the water balance is off by more than 0.01 % (up to 0.1 % on the few cases that say so), or when the error does not fall as fast as the
order of convergence the case declares. A case without an order says why in its field `why`.

A limit is twice the error measured when the case was written, and not above the tolerance of
HydroModPy 2, except where a comment beside the limit gives the reason. It is no smaller than 1e-6 m on a head, unless HydroModPy 2 asked for less,
because under that the error is the one of the closure of the solver and changes with the machine.

## The files

- `grid.py`: what a case is, and how it is played and judged.
- `cases/`: one file per family of problems. The docstring gives the equation, its assumptions and
  its author, and the dict `CASES` at the end names the cases.
- `meshes.py`, `models.py`, `measures.py`: the boxes and triangles, the one-layer model, the profiles
  along a strip and around a centre that the cases share.
- `run_cases.py`: the command above. `results.json` is its last full run, and the validation page of
  the documentation is drawn from it.

`tests/validation/test_grid.py` plays the same grid under pytest. The problems whose reference is not
a closed form stay in `tests/validation/`: published lakes and streams (`numerical/`), manufactured
solutions (`mms/`) and synthetic calibrations (`calibration/`).

## Add a case

Copy `cases/dupuit_fixed_head_1d.py`. Write the exact solution first and check it by hand: its
boundary values, its units, and that it satisfies the equation. Then write `build`, which returns the
Model for a cell size and a mesh, and `compare`, which returns named errors. Play it, set the limits,
and add the dict of the file to the line of `cases/__init__.py`.
