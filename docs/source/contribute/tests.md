# Tests

A test writes only in its scratch folder and never mocks what it tests. Set the scratch root
once, one folder for each pytest, on a disk rather than a RAM disk.

```bash
export HMP_TEST_SCRATCH_ROOT=~/.cache/hmp-scratch
```

## The five families

`tests/unit/` checks the kernels in tables, one row per case. `tests/scenarios/` plays one
chain end to end per file, on the small projects of `tests/scenarios/projects/`.
`tests/refusals/` gives one bad input per row with the error class, code and sentence it must
give. `tests/ports/` has one file for each registry that accepts plugins, run on every name of
it. `tests/architecture/` checks the layers, the registries, the import time, two runs in two
threads and the frozen formats.

```bash
python -m pytest tests/unit tests/refusals tests/ports tests/architecture \
    --ignore=tests/unit/test_whitebox.py -m "not whitebox" -n 6 -q
python -m pytest tests/scenarios -n 6 -q
```

`tests/unit/test_whitebox.py` drives a native library that can end the whole process, so run it
alone, without `-n`. Tests that need a solver are marked `binary` and need
`hmp install-binaries`. The tests marked `petsc` need PETSc from conda-forge and skip
elsewhere. The tests marked `windows` skip on other systems.

## Validation and regression

`tests/validation/` compares a result with an analytical or reference solution. The grid of
exact solutions also runs as a command, see {doc}`add-a-validation-case`.

```bash
python -m pytest tests/validation -n 6 -q
python -m validation_cases.run_cases --jobs 8
```

`tests/regression/` plays small projects and refuses a signature number that moved beyond its
tolerance.

```bash
python -m pytest tests/regression -m "not whitebox" -n 6 -q
python -m pytest tests/regression -m whitebox -q      # alone, no -n
```

A change of number that you want is written with

```bash
python -m tests.regression.make_signatures --write
```

and listed under `Numbers` in the changelog. `tests/frozen/` keeps one run of each stored
format, which the architecture tests open again, see {doc}`the-run-folder`.

## Which to run

A change of a kernel needs `unit` and its refusals. A change of a solver or of the Model needs
`ports`, `scenarios`, `validation` and `regression`. A new module needs `architecture`. CI runs
the four fast families on Linux, Windows and macOS, the scenarios and the fast validation on
Linux, and each night the whole validation grid, the slow cases, the network tests and PETSc.

Before a commit, the ruff hook runs `ruff check` and `ruff format`. CI also runs `mypy` as
advice only.
