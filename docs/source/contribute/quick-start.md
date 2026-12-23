# Quick start

You need Python 3.12 or 3.13 and git. {doc}`../get-started/install` covers the other ways to
install the library.

```bash
git clone https://github.com/HydroModPy/HydroModPy.git
cd HydroModPy
python -m venv .venv && source .venv/bin/activate
pip install -e ".[test,dev]"
hmp install-binaries       # MODFLOW, into the folder `hmp doctor` names
pre-commit install         # ruff at every commit
```

The install is editable, so a change in `hydromodpy/` is what `hmp` runs next. Two extras
matter for some work: `calibration` for the population methods and `docs` to build this site.

Run one test and one project. Tests write in a scratch folder, which you set once, on a disk
and not in a RAM disk.

```bash
export HMP_TEST_SCRATCH_ROOT=~/.cache/hmp-scratch
python -m pytest tests/unit/test_scoring.py -q
hmp init ~/demo
hmp run ~/demo/project.toml
hmp show ~/demo/runs/demo
```

Before a commit, the hook runs `ruff check` and `ruff format`. {doc}`tests` says which tests
to run for which change.
