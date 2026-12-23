"""HydroModPy: catchment-scale shallow groundwater models, as functions a script calls.

    import hydromodpy as hmp
    run = hmp.run(hmp.config.load("project.toml"))      # what `hmp run project.toml` does
    run.field("water_table_depth").isel(time=-1)
    hmp.runs.open("runs/demo").table("budgets")         # an older run
    hmp.figures.hydrograph(run)                         # a matplotlib Figure

A script may write the tables of the project itself, `hmp.config.from_dict({"site": ...})`.

One step at a time, with your own hands on the Model between two:

    prepared = hmp.prepare(project)                     # site, data, mesh and Model
    model = dataclasses.replace(prepared.model, K=2 * prepared.model.K)
    run = hmp.run(project, model=model)

The names below are loaded on first use, so `import hydromodpy` stays fast.
"""

from __future__ import annotations

import os
from importlib import import_module

# A PROJ_DATA left by conda, QGIS or a database can name a folder that rasterio does not read, and
# every CRS then fails. It is set once here, for `hmp` and for a script, before a library loads PROJ.
if "PROJ_DATA" in os.environ or "PROJ_LIB" in os.environ:
    from hydromodpy.platform import bootstrap_proj

    bootstrap_proj()

FACADE = {
    "run": "hydromodpy.pipeline.run",
    "prepare": "hydromodpy.pipeline.prepare",
    "solver_of": "hydromodpy.pipeline.prepare",
    "calibrate": "hydromodpy.pipeline.calibrate",
    "spinup": "hydromodpy.pipeline.spinup",
    "replay": "hydromodpy.pipeline.replay",
    "overview": "hydromodpy.pipeline.overview",
    "report": "hydromodpy.figures.report",
    "Run": "hydromodpy.runs.run",
    "Call": "hydromodpy.call",
    "Clock": "hydromodpy.call",
    "Grid": "hydromodpy.grid",
    "Model": "hydromodpy.model",
    "build": "hydromodpy.model",
    "changed": "hydromodpy.model",
    "Sim": "hydromodpy.solvers",
    "StepView": "hydromodpy.solvers",
    "StepStart": "hydromodpy.solvers.forcing",
    "SOLVERS": "hydromodpy.solvers",
    "TRANSPORTS": "hydromodpy.solvers",
    "solve": "hydromodpy.solvers",
    "read": "hydromodpy.solvers",
    "check": "hydromodpy.solvers",
    "MemoryStore": "hydromodpy.store",
    "TABLES": "hydromodpy.store",
    "FIELDS": "hydromodpy.fields",
    "METRICS": "hydromodpy.scoring",
    "TimeAxis": "hydromodpy.time",
    "axis": "hydromodpy.time",
    "to_si": "hydromodpy.units",
}
"""Public name -> the module that defines it."""

FOLDERS = {
    "config": "hydromodpy.config",
    "runs": "hydromodpy.runs",
    "sites": "hydromodpy.campaign.sites",
    "campaign": "hydromodpy.campaign",
    "calibration": "hydromodpy.calibration",
    "figures": "hydromodpy.figures",
}
"""Public name -> the module it is: `hmp.runs.find`, `hmp.sites.read`."""

__all__ = sorted([*FACADE, *FOLDERS, "__version__"])


def __getattr__(name: str):
    """Give a public name of the package, loaded on first use.

    Parameters
    ----------
    name : str
        Attribute asked on the package.

    Returns
    -------
    Any
        The package version, a folder module of `FOLDERS`, or a name of `FACADE`.

    Raises
    ------
    AttributeError
        When the name is not public.
    """
    if name == "__version__":
        from importlib.metadata import version

        return version("hydromodpy")
    if name in FOLDERS:
        return import_module(FOLDERS[name])
    if name not in FACADE:
        raise AttributeError(f"module 'hydromodpy' has no attribute {name!r}")
    return getattr(import_module(FACADE[name]), name)


def __dir__() -> list[str]:
    """List the names of the package, the lazy ones included.

    Returns
    -------
    list[str]
        Sorted names.
    """
    return sorted([*globals(), *FACADE, *FOLDERS, "__version__"])
