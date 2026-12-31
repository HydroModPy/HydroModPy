"""A MODFLOW 6 run played again with a few numbers changed.

A calibration plays the same mesh and the same periods hundreds of times. `rerun` keeps the
input files of a run and writes again only the packages whose numbers moved. It gives the same
numbers as a new build, so a reader who wants the physics can leave this file out.
"""

from __future__ import annotations

import dataclasses
import shutil
from pathlib import Path

import numpy as np

from hydromodpy.call import Call
from hydromodpy.errors import SolverError
from hydromodpy.model import Model, changed
from hydromodpy.model.boundaries import Drain
from hydromodpy.model.initial import HeadRule, PriorState, SteadyStart
from hydromodpy.solvers import LABEL_FIELDS, Sim, bring, work_folder
from hydromodpy.solvers.forcing import APPLIED_FORCING
from hydromodpy.solvers.modflow6.initial_state import steady_start
from hydromodpy.solvers.modflow6.options import Options
from hydromodpy.solvers.modflow6.packages import (
    areal_rates,
    changing_periods,
    drain_period_data,
    k_tensor_kwargs,
    vertical_conductivity,
    xt3d_enabled,
)
from hydromodpy.solvers.modflow6.results import MEANS_FOLDER
from hydromodpy.solvers.modflow6.streams import stores_water

# %% constants
MUTABLE = frozenset({"K", "K33", "K22", "angles", "Sy", "Ss", "boundaries", "recharge"})
"""Model fields `rerun` can rewrite in place. NPF and STO carry the properties, DRN the
`boundaries` (only when they differ by nothing but the conductance of the drains), RCHA the
`recharge` (only when its shape and form did not change); `rerun` refuses any other form
of these two fields and `solve` builds."""

STEADY_START_FIELDS = frozenset({"K", "K33", "K22", "angles", "boundaries", "recharge"})
"""The MUTABLE fields that reach the steady solve behind a `SteadyStart`. A change of Sy or
Ss alone leaves its start head alone: in a steady period the storage does not enter."""

OUTPUTS = shutil.ignore_patterns(
    "*.hds",
    "*.cbc",
    "*.lst",
    "*.grb",
    "*.csv",
    "*.obs.bin",
    "*.lak.stage",
    "*.stdout",
    "*.stderr",
    "lake_rules.json",
    APPLIED_FORCING,
    MEANS_FOLDER,
)
"""What a rerun never links from the folder of the run it starts from: MODFLOW 6 and the
runners truncate their outputs in place, so a hard link would let the new run write into
the files of the old one."""


# %% running again
def rerun(sim: Sim, model: Model, call: Call) -> Sim | None:
    """A copy of a solved simulation where only the rerunnable fields of the Model moved.

    `MUTABLE` is served, plus two finer forms: `boundaries` that differ only by the
    conductance of the drains (the DRN package is rewritten), and a `recharge` whose shape
    and form did not change (the RCHA package is rewritten). A `SteadyStart` is computed
    again by the same code as `build` when a field that reaches the steady solve moved.
    Anything else gives None, and `solve` builds.

    The flopy objects of `sim` are reused, so they move to the folder of the rerun and hold
    its values: `sim` keeps its heads, its means and its files on disk, but `spent` marks
    it and a rerun from a spent Sim is refused, because the objects no longer hold the
    values of `sim`.

    Parameters
    ----------
    sim : Sim
        Solved flow run whose files and flopy objects are reused.
    model : Model
        Model with the changed values.
    call : Call
        Bounds and working folder of this run.

    Returns
    -------
    Sim | None
        Sim of the rerun, with its input files written and not yet solved, or None when `solve` has
        to build.

    Raises
    ------
    SolverError
        When a rerun already took the flopy objects of `sim`.
    """
    native, options = sim.native, sim.options
    if native.get("spent", False):
        raise SolverError(
            "a rerun already took the flopy objects of this Sim, they write in the folder of "
            "that rerun now; rerun from that Sim or build again",
            code="E407",
        )
    moved = changed(sim.model, model) - LABEL_FIELDS
    if not (
        "heads" in native
        and moved <= MUTABLE
        and isinstance(model.initial, HeadRule | PriorState | SteadyStart)
        and k_tensor_kwargs(model).keys() == k_tensor_kwargs(sim.model).keys()
        and xt3d_enabled(model, options) == xt3d_enabled(sim.model, options)
        and ("boundaries" not in moved or drains_only(sim.model.boundaries, model.boundaries))
        and (
            "recharge" not in moved
            or recharge_form(sim.model.recharge) == recharge_form(model.recharge)
        )
        # the start stages of the reaches come from a steady solve that these fields reach
        and not (stores_water(model) and moved & STEADY_START_FIELDS)
    ):
        return None
    # from here the flopy objects of `sim` belong to the rerun, win or fail
    native["spent"] = True
    with work_folder(call, native["name"]) as folder:
        flopy_sim, gwf, ic = native["flopy"], native["gwf"], native["ic"]
        packages = changed_packages(model, moved, options)
        # the same rule as `set_start_state`: a steady run does not depend on its start
        restart = (
            not np.all(model.time.steady)
            and isinstance(model.initial, SteadyStart)
            and bool(moved & STEADY_START_FIELDS)
        )
        skip = frozenset(gwf.get_package(pname).filename for pname in packages) | (
            frozenset({ic.filename}) if restart else frozenset()
        )
        flopy_sim.simulation_data.mfpath.set_sim_path(str(folder), True)
        link_run_files(sim.folder, folder, skip)
        for pname, arrays in packages.items():
            write_package(gwf.get_package(pname), folder, arrays)
        fresh = {
            "name": native["name"],
            "sim_name": native["sim_name"],
            "flopy": flopy_sim,
            "gwf": gwf,
            "ic": ic,
            "lakes": native["lakes"],
            "streams": native["streams"],
            "written": True,
        }
        new = Sim(model, options, call, solver="modflow6", native=fresh, folder=folder)
        if restart:
            ic.strt.set_data(steady_start(new).head)
            write_package(ic, folder, {})
    return new


# %% what has changed
def changed_packages(after: Model, moved: set[str], options: Options) -> dict[str, dict]:
    """The flopy packages the moved fields reach, with their new data, by package name.

    Parameters
    ----------
    after : Model
        Model with the new values.
    moved : set[str]
        Names of the Model fields that changed. Set in `solvers.modflow6.rerun.rerun`.
    options : Options
        Options of the flow solver, from `[solver]`.

    Returns
    -------
    dict[str, dict]
        New data of each package to rewrite, by package name then by flopy argument.
    """
    packages = {}
    if moved & {"K", "K33", "K22", "angles"}:
        packages["NPF"] = {
            "k": np.asarray(after.K, dtype=float),
            "k33": vertical_conductivity(after, options.equal_thickness),
        } | k_tensor_kwargs(after)
    if moved & {"Sy", "Ss"}:
        packages["STO"] = {
            "sy": np.asarray(after.Sy, dtype=float),
            "ss": np.asarray(after.Ss, dtype=float),
        }
    if "boundaries" in moved:
        rows = [b for b in after.boundaries if isinstance(b, Drain)]
        packages["DRN"] = {
            "stress_period_data": drain_period_data(after, rows, options.flow_terms.drain_depth)
        }
    if "recharge" in moved:
        packages["RCHA"] = {"recharge": areal_rates(after.recharge)}
    return packages


def recharge_form(rates: np.ndarray | None) -> tuple | None:
    """The shape and form of a recharge field: None, or (shape, written periods, uniform flags).

    `areal_rates` writes only the periods whose values differ from the period before, and
    one number when a period is the same everywhere, so a rerun may rewrite RCHA only when
    this does not change: steady or by period, by cell or uniform.

    Parameters
    ----------
    rates : np.ndarray | None
        Recharge rates of a Model, None without recharge. From `Model.recharge`.

    Returns
    -------
    tuple | None
        Shape, periods that are written and uniform flag of each period, None without recharge.
    """
    if rates is None:
        return None
    rates = np.atleast_2d(np.asarray(rates, dtype=float))
    return (
        rates.shape,
        tuple(changing_periods(rates)),
        tuple(bool(np.ptp(rates[kper]) == 0.0) for kper in range(rates.shape[0])),
    )


def drains_only(before: tuple, after: tuple) -> bool:
    """Whether `after` differs from `before` only by the conductance of the drain rows.

    Same kinds in the same order, and for each drain the same layers, cells, elevations
    and periods. Any other difference in `boundaries` needs a new build.

    Parameters
    ----------
    before : tuple
        Boundaries of the Model of the earlier run. From `Model.boundaries`.
    after : tuple
        Boundaries of the new Model. From `Model.boundaries`.

    Returns
    -------
    bool
        True when only the conductance of the drains differs.
    """
    if len(before) != len(after):
        return False
    for a, b in zip(before, after, strict=True):
        if type(a) is not type(b):
            return False
        if isinstance(a, Drain):
            same = (
                np.array_equal(a.layers, b.layers)
                and np.array_equal(a.cells, b.cells)
                and np.array_equal(a.elevation, b.elevation)
                and np.shape(a.conductance) == np.shape(b.conductance)
                and (a.periods is None) == (b.periods is None)
                and (a.periods is None or np.array_equal(a.periods, b.periods))
            )
            if not same:
                return False
        elif not same_boundary(a, b):
            return False
    return True


def same_boundary(a, b) -> bool:
    """Whether two boundary rows of another kind than a drain are equal, arrays by value.

    Parameters
    ----------
    a : boundary
        First boundary row, of a kind other than a drain. Set in
        `solvers.modflow6.rerun.drains_only`.
    b : boundary
        Second boundary row. Set in `solvers.modflow6.rerun.drains_only`.

    Returns
    -------
    bool
        True when both have the same kind and equal fields.
    """
    if type(a) is not type(b):
        return False
    for f in dataclasses.fields(a):
        x, y = getattr(a, f.name), getattr(b, f.name)
        if isinstance(x, np.ndarray) or isinstance(y, np.ndarray):
            if np.shape(x) != np.shape(y) or not np.array_equal(np.asarray(x), np.asarray(y)):
                return False
        elif x != y:
            return False
    return True


# %% files
def link_run_files(source: Path, folder: Path, skip: frozenset[str]) -> None:
    """Hard-link the input files of a solved run into `folder`, never an output.

    `skip` names the inputs of the packages rewritten in `folder`, they are written fresh
    there. An output is never linked: MODFLOW 6 truncates it in place, so a link would let
    the new run write into the files of the old one.

    Parameters
    ----------
    source : Path
        Folder of the solved run. From `Sim.folder`.
    folder : Path
        Folder of the rerun. From `solvers.work_folder`.
    skip : frozenset[str]
        Names of the input files that the rerun writes again. Set in `solvers.modflow6.rerun.rerun`.
    """
    bring(
        (
            path
            for path in source.iterdir()
            if path.is_file()
            and path.name not in skip
            and path.name not in OUTPUTS(str(source), [path.name])
        ),
        folder,
    )


def write_package(package, folder: Path, arrays: dict) -> None:
    """Set the new data of one package and write it in `folder`, by the same writer and digits.

    Its file is unlinked first, so a rewritten input can never stay linked to the folder of
    the run it comes from.

    Parameters
    ----------
    package : flopy package
        Package to update and write. From `Sim.native` or set in `solvers.modflow6.rerun.rerun`.
    folder : Path
        Folder of the rerun. From `solvers.work_folder`.
    arrays : dict
        New data by the name of the package attribute, empty to only write the package. Set in
        `solvers.modflow6.rerun.rerun`.
    """
    for name, values in arrays.items():
        getattr(package, name).set_data(values)
    (folder / package.filename).unlink(missing_ok=True)
    package.write()
