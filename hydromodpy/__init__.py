"""HydroModPy: catchment-scale shallow groundwater models, as functions a script calls.

    import hydromodpy as hmp
    result = hmp.run_file("project.toml")          # what `hmp run project.toml` does
    config = hmp.load("project.toml")              # the options of every section
    sim = hmp.solve(model, "modflow6", options, hmp.Call.local("."))

The names below are loaded on first use, so `import hydromodpy` stays fast.
"""

from __future__ import annotations

from importlib import import_module

FACADE = {
    "load": "hydromodpy.config.load",
    "run": "hydromodpy.pipeline.run",
    "run_file": "hydromodpy.pipeline.run",
    "Result": "hydromodpy.pipeline.run",
    "Call": "hydromodpy.call",
    "Clock": "hydromodpy.call",
    "Grid": "hydromodpy.grid",
    "Model": "hydromodpy.model",
    "build": "hydromodpy.model",
    "changed": "hydromodpy.model",
    "Sim": "hydromodpy.solvers",
    "StepView": "hydromodpy.solvers",
    "SOLVERS": "hydromodpy.solvers",
    "TRANSPORTS": "hydromodpy.solvers",
    "solve": "hydromodpy.solvers",
    "read": "hydromodpy.solvers",
    "check": "hydromodpy.solvers",
    "StepStart": "hydromodpy.solvers.forcing",
    "replay": "hydromodpy.solvers.forcing",
    "MemoryStore": "hydromodpy.store",
    "TABLES": "hydromodpy.store",
    "FIELDS": "hydromodpy.fields",
    "METRICS": "hydromodpy.scoring",
    "TimeAxis": "hydromodpy.time",
    "axis": "hydromodpy.time",
    "to_si": "hydromodpy.units",
}
"""Public name -> the module that defines it."""

__all__ = sorted(FACADE)


def __getattr__(name: str):
    if name not in FACADE:
        raise AttributeError(f"module 'hydromodpy' has no attribute {name!r}")
    return getattr(import_module(FACADE[name]), name)


def __dir__() -> list[str]:
    return sorted([*globals(), *FACADE])
