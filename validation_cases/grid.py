"""The validation grid: play one analytical case on every solver and mesh that accepts it.

A case is a problem with a known answer, written once in `cases/`. It builds a `Model` for a cell
size h and a mesh, and compares what a solver found with the closed-form solution. The grid
finds the solvers that support the case, plays it at the cell size h and at h / 2, and measures
the order of convergence

    p = log2(e(h) / e(h / 2)),

with e the main error of the case. The error at h must stay under the limit written in the
case, and p over its least order. Everything is in SI units (m, s, m/s, m3/s).

Reference for the method: Roache (1998), Verification and Validation in Computational Science
and Engineering, ch. 5.
"""

from __future__ import annotations

import importlib.util
import platform
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType

import numpy as np

from hydromodpy.call import Call
from hydromodpy.model import Model
from hydromodpy.platform import bin_dir, binary_name
from hydromodpy.solvers import SOLVERS, TRANSPORTS, Sim, read, solve
from hydromodpy.store import MemoryStore

LABELS = {
    ("modflow6", "regular"): "modflow6",
    ("modflow6", "triangle"): "modflow6_irregular_tri",
    ("modflow6", "voronoi"): "modflow6_voronoi",
    ("modflow_nwt", "regular"): "modflow_nwt",
    ("boussinesq", "triangle"): "boussinesq_local",
    ("linear_reservoir", "catchment"): "linear_reservoir",
}
"""(solver, mesh) -> the name of the column in the validation matrix."""

PETSC_LABEL = "boussinesq"
"""The Boussinesq solver with its PETSc engine, a column of its own beside `boussinesq_local`."""

CLOSURE = {
    "modflow6": {
        # MODERATE is BCGS + ILU(0): the ILUT of COMPLEX stagnates on triangles with XT3D
        "complexity": "moderate",
        "outer_dvclose": 1e-8,
        "inner_dvclose": 1e-9,
        "inner_rclose": 1e-9,
    },
    "modflow_nwt": {"headtol": 1e-9, "fluxtol": 1e-10},
    # a fine triangle receives about 1e-8 m3/s of recharge, so the default closure stops too early
    "boussinesq": {"tolerance_flux": 1e-12, "tolerance_head": 1e-10},
    "linear_reservoir": {},
}
"""Solver -> options tight enough to measure the error of the scheme and not the one of the closure."""

EXACT_BELOW = 1.0e-7
"""Under this main error the scheme is exact on the case up to its closure: no order is measured."""

BUDGET_LIMIT_PERCENT = 1.0e-2
"""Largest water balance error of a case. The solvers close at 1e-9 m, so a larger one is a bug."""


@dataclass(frozen=True)
class Played:
    """A solved case, as its comparison reads it.

    `times` is the end of each stress period [s since the start of the run], `(nper,)`.
    `fields` has the names and the units of `hydromodpy.fields.FIELDS`, with the periods first:
    `fields["head"]` is `(nper, nlay, n)` in m. `tables` has the ones of `hydromodpy.store.TABLES`.
    """

    model: Model
    h: float
    times: np.ndarray
    fields: Mapping[str, np.ndarray]
    tables: Mapping[str, object]
    sim: Sim

    @property
    def heads(self) -> np.ndarray:
        """The head of the first layer at the end of each period [m], `(nper, n)`."""
        return np.asarray(self.fields["head"], dtype=float)[:, 0, :]


@dataclass(frozen=True)
class Comparison:
    """The errors of a run against the exact solution, and the curve that shows them.

    `errors` names each error, in the unit its limit has. `x`, `exact` and `computed` are the
    profile or the series a figure draws, and `axes` its two axis titles.
    """

    errors: dict[str, float]
    x: np.ndarray
    exact: np.ndarray
    computed: np.ndarray
    axes: tuple[str, str] = ("x (m)", "head (m)")


@dataclass(frozen=True)
class Case:
    """One problem with an exact solution. The docstring of its file gives the equation.

    `needs` are the traits of `hydromodpy.model` a solver must support. `limits` gives the largest
    value of each error at `h`, per label of `LABELS`; the labels it names are the ones played.
    `order` is the least order of convergence of the error `primary`, None when the order means
    nothing here, and `why` then says the reason. `options` replaces options of a solver.
    """

    id: str
    title: str
    source: str  # author (year) of the exact solution
    needs: frozenset[str]
    h: float  # m, the cell size the limits hold at
    primary: str
    build: Callable[[float, str], Model]
    compare: Callable[[Played], Comparison]
    limits: Mapping[str, Mapping[str, float]]
    order: float | None = 0.8
    why: str = ""
    options: Mapping[str, Mapping[str, object]] = field(default_factory=dict)
    follow: Mapping[str, tuple[str, object, str]] = field(default_factory=dict)
    """Flow solver -> the transport played behind it: (name in TRANSPORTS, its options, its label)."""
    budget_limit: float = BUDGET_LIMIT_PERCENT
    slow: bool = False


@dataclass(frozen=True)
class Variant:
    """One solver on one mesh, with what this machine misses to play it (None when nothing does)."""

    label: str
    solver: str
    mesh: str
    engine: str | None = None
    missing: str | None = None


def variants(case: Case) -> list[Variant]:
    """The solvers and meshes the limits of a case name, refused when a solver lacks a trait."""
    known = {
        label: Variant(label, *pair, missing=missing(pair[0], case))
        for pair, label in LABELS.items()
    }
    known[PETSC_LABEL] = Variant(
        PETSC_LABEL, "boussinesq", "triangle", "petsc", missing("boussinesq", case, "petsc")
    )
    out = []
    for label in case.limits:
        variant = known[label]
        module = SOLVERS[variant.solver]
        lacking = case.needs - module.SUPPORTS
        if lacking or variant.mesh not in module.MESHES:
            raise ValueError(f"{case.id}: {variant.solver} does not support {sorted(lacking)}")
        out.append(variant)
    return out


def binaries_of(solver: str, case: Case | None = None) -> tuple[str, ...]:
    """The programs a case runs on a solver, with the one of the transport that follows it."""
    modules = [SOLVERS[solver]]
    if case is not None and solver in case.follow:
        modules.append(TRANSPORTS[case.follow[solver][0]])
    return tuple(dict.fromkeys(stem for m in modules for stem in getattr(m, "BINARIES", ())))


def missing(solver: str, case: Case | None = None, engine: str | None = None) -> str | None:
    """What this machine lacks to run a solver, or a case on it, None when it has everything."""
    if engine == "petsc" and importlib.util.find_spec("petsc4py") is None:
        return "petsc4py is not installed"
    if engine == "petsc" and platform.system() != "Linux":
        return "the PETSc engine runs on Linux only"
    for stem in binaries_of(solver, case):
        name = binary_name(stem, library=stem.startswith("lib"))
        if not (bin_dir() / name).is_file():
            return f"{name} is not in {bin_dir()}"
    return None


def options_of(case: Case, variant: Variant):
    """The options of the solver: tight closures, then what the case replaces."""
    chosen = {**CLOSURE[variant.solver], **case.options.get(variant.solver, {})}
    if variant.engine == "petsc":
        steady = bool(np.all(case.build(case.h, variant.mesh).time.steady))
        chosen |= {"engine": "petsc", "surface": "vi_obstacle" if steady else "ts_vi_obstacle"}
    return SOLVERS[variant.solver].Options(**chosen)


def solved(case: Case, variant: Variant, h: float, folder: Path) -> Played:
    """Solve a case on one solver and mesh at the cell size `h` [m]."""
    model = case.build(h, variant.mesh)
    call = Call.local(folder)
    sim = solve(model, variant.solver, options_of(case, variant), call)
    store = MemoryStore(precision="exact")
    read(sim, store)
    if case.follow:
        name, options, label = case.follow[variant.solver]
        sim = solve(model, name, options, call, upstream=(sim,), label=label)
        read(sim, store)
    starts = model.time.start.astype("datetime64[s]").astype(np.int64)
    return Played(
        model=model,
        h=h,
        times=(store.time - starts).astype(float),
        fields=MappingProxyType(store.fields),
        tables=MappingProxyType(store.tables),
        sim=sim,
    )


def budget_error(played: Played) -> float:
    """The largest water balance error of a run, in % of the water that entered or left."""
    if "mass_balance" in played.tables:
        return float(np.nanmax(np.abs(played.tables["mass_balance"]["percent_error"])))
    flows = played.tables["budgets"].groupby("timestep")[["flux_in", "flux_out"]].sum()
    gap = (flows["flux_in"] - flows["flux_out"]).abs()
    return float(100.0 * (gap / flows.max(axis=1).clip(lower=np.finfo(float).tiny)).max())


def play(case: Case, variant: Variant, folder: Path, order: bool = True) -> dict:
    """Play a case on one solver and mesh, and judge it.

    The answer holds the errors at `h` and, when `order` asks for it, at `h / 2`, the order of
    convergence, the limits, the curve at `h` and `faults`, one sentence per limit passed.
    """
    started = time.perf_counter()
    coarse = solved(case, variant, case.h, folder / "h")
    found = case.compare(coarse)
    errors = found.errors | {"budget_percent": budget_error(coarse)}
    halved, p = None, None
    if order and case.order is not None:
        halved = case.compare(solved(case, variant, case.h / 2.0, folder / "h2")).errors
        p = convergence_order(errors[case.primary], halved[case.primary])
    limits = {**case.limits[variant.label], "budget_percent": case.budget_limit}
    return {
        "case": case.id,
        "title": case.title,
        "source": case.source,
        "label": variant.label,
        "solver": variant.solver,
        "mesh": variant.mesh,
        "h": case.h,
        "cells": coarse.model.grid.n_cells,
        "primary": case.primary,
        "errors": errors,
        "errors_h2": halved,
        "order": p,
        "least_order": case.order,
        "why_no_order": case.why,
        "limits": limits,
        "faults": faults(errors, limits, p, case.order, halved),
        "curve": {
            "x": np.asarray(found.x, dtype=float).tolist(),
            "exact": np.asarray(found.exact, dtype=float).tolist(),
            "computed": np.asarray(found.computed, dtype=float).tolist(),
            "axes": list(found.axes),
        },
        "seconds": time.perf_counter() - started,
    }


def convergence_order(error_h: float, error_h2: float) -> float | None:
    """`log2(e(h) / e(h / 2))`, None when the scheme is exact on the case."""
    if max(abs(error_h), abs(error_h2)) < EXACT_BELOW:
        return None
    return float(np.log2(abs(error_h) / max(abs(error_h2), np.finfo(float).tiny)))


def faults(
    errors: Mapping[str, float],
    limits: Mapping[str, float],
    p: float | None,
    least: float | None,
    halved: Mapping[str, float] | None = None,
) -> list[str]:
    """What fails a case: an error over its limit, one without a limit, an order too low."""
    out = [f"{name} has no limit" for name in errors if name not in limits]
    out += [f"the limit {name} has no error" for name in limits if name not in errors]
    for name in sorted(set(errors) & set(limits)):
        if not abs(errors[name]) <= limits[name]:  # a NaN fails too
            out.append(f"{name} is {errors[name]:.3g}, over its limit {limits[name]:.3g}")
    out += [
        f"{name} is {error:.3g} at half the cell size"
        for name, error in (halved or {}).items()
        if not np.isfinite(error)
    ]
    if p is not None and least is not None and p < least:
        out.append(f"the order of convergence is {p:.2f}, under {least:g}")
    return out
