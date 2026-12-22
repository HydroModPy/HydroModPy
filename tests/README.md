# The tests of HydroModPy

Five families under `tests/`, plus the validation cases and the frozen regression.
Every test writes only in its scratch folder. A test never mocks what it tests.

Set the scratch root before any run, one folder per pytest, never /tmp (a RAM disk here):

```bash
export HMP_TEST_SCRATCH_ROOT=~/.cache/hmp-cible-scratch/my-suite
```

## The five families

- `tests/unit/` — the kernels in tables, one row per case, values from the reference.
- `tests/scenarios/` — one chain that runs end to end per test file, on the projects of
  `tests/scenarios/projects/`.
- `tests/refusals/` — one input per row with its error class, code and sentence.
- `tests/ports/` — one file per port registry, parametrized on its names.
- `tests/architecture/` — the layers, the registries, two runs in two threads of one
  process, the import time, and the frozen formats.

```bash
python -m pytest tests/unit tests/refusals tests/ports tests/architecture -n 6 -q
python -m pytest tests/scenarios -n 6 -q
```

The families need the solver binaries: `hmp install-binaries` once, into the folder
`hmp doctor` names (HMP_BIN). Tests that need one are marked `binary`.

## Validation and regression

`tests/validation/` compares a simulated result to an analytical or reference solution,
marked `analytical`, `fast` or `slow`. The whole case matrix also runs as one command:

```bash
python -m validation_cases.run_cases --jobs 8
```

`tests/regression/` runs small projects and compares their heads, budgets and flows to
`signatures.json`, the numbers of HydroModPy 2. `python -m tests.regression.make_signatures`
prints the difference before it writes a new file.

`tests/frozen/` holds one run archive per format and `names.tsv` for the names;
`tests/architecture/test_frozen_formats.py` reads them, and `python -m tests.frozen.make`
rewrites them before a format is published.

## Whitebox, PETSc, Windows

`tests/unit/test_whitebox.py` drives the Whitebox native binding, which calls
`process::exit`: run it alone, never under xdist.

```bash
python -m pytest tests/unit/test_whitebox.py -q        # no -n
```

The tests marked `petsc` need PETSc and petsc4py, which come from conda-forge only; run
them in the `hmp_petsc` environment of the nightly workflow (`-m petsc`), they skip
elsewhere. The tests marked `windows` prove a Windows behaviour and skip on another
system.
