"""The signature of a run of `tests/regression/projects/`: the few numbers that protect a real
catchment, where a validation case has an exact solution and a catchment has only the number the
former version gave and that we accepted.

Each project is played by `play` in a scratch folder, and `signature_of_run` reads from its run
folder: the head statistics, the water-table depth quantiles, the mean outlet discharge, each
budget term of the domain averaged over the run, and, where the project has them, the mean lake
stage, the mean concentration and the median particle travel time. `signatures.json` keeps those
numbers with their unit and where they come from: the v2 frozen at 74654eb1d when the oracle case
holds them and the target agrees within the tolerance, the target otherwise with a note naming
the decision.

Tolerances: heads (and the stage, in m) at 1 cm or 1e-3 of the head range of the project, flows,
budget terms, concentrations and travel times at 1e-3 relative, counts exactly.

    python -m tests.regression.make_signatures            # print new beside old
    python -m tests.regression.make_signatures --write    # refresh signatures.json
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
SIGNATURES = HERE / "signatures.json"
PROJECTS_FOLDER = HERE / "projects"
REPO = HERE.parents[1]
EXAMPLES_DATA = REPO / "examples" / "data"
"""The data root the projects read through `data:` paths (DEM of Naizin, ...)."""

HEAD_ATOL_M = 0.01
"""Heads compare at 1 cm, or ..."""

HEAD_RANGE_RTOL = 1e-3
"""... at 1e-3 of the head range of the project, whichever is larger."""

FLOW_RTOL = 1e-3
"""Flows, budget terms, concentrations and travel times compare at 1e-3 relative."""

FLOW_ATOL = 1e-12
"""Absolute floor of the flow tolerance, in the unit of the number: a v2 zero is a zero."""

WTD_QUANTILES = (0.05, 0.5, 0.95)
"""The quantiles of the water-table depth the signature keeps."""

UNITS = {
    "cells": "1",
    "steps": "1",
    "head_min": "m",
    "head_mean": "m",
    "head_max": "m",
    "wtd_p05": "m",
    "wtd_p50": "m",
    "wtd_p95": "m",
    "discharge_mean": "m3/s",
    "stage_mean": "m",
    "concentration_mean": "kg/m3",
    "travel_time_median": "s",
}
"""The unit of every number but the budget terms, which the table gives in m3/s."""


def play(name: str, scratch: Path):
    """Play the project `name` in `scratch/<name>` and give its sealed run.

    The project folder is copied whole, so its input files come along, and the data root is
    `examples/data` of the repository for the `data:` paths. Figures are left out: they are not
    part of the signature.
    """
    from hydromodpy.call import Call
    from hydromodpy.config.load import load
    from hydromodpy.pipeline.run import run

    folder = scratch / name
    if folder.exists():
        shutil.rmtree(folder)
    shutil.copytree(PROJECTS_FOLDER / name, folder)
    project = load(folder / "project.toml")
    done = run(project, Call.local(folder, data_root=EXAMPLES_DATA), draw=False)
    assert done.status == "completed", f"{name} is {done.status}, not completed"
    return done


def signature_of_run(run) -> dict[str, float]:
    """The numbers of one run, by name: `cells`, `head_mean`, `budget_drain`, `stage_mean`, ..."""
    out: dict[str, float] = {}
    head = np.asarray(run.field("head").values, dtype="float64")
    out["cells"] = float(run.grid().n_cells)
    out["steps"] = float(head.shape[0])
    out["head_min"] = float(np.nanmin(head))
    out["head_mean"] = float(np.nanmean(head))
    out["head_max"] = float(np.nanmax(head))
    depth = np.asarray(run.field("water_table_depth").values, dtype="float64")
    for q in WTD_QUANTILES:
        out[f"wtd_p{int(round(q * 100)):02d}"] = float(np.nanquantile(depth, q))
    out["discharge_mean"] = float(run.series("discharge", station="catchment").mean())
    budgets = run.table("budgets")
    domain = budgets[budgets["zone_id"] == "domain"]
    for term in sorted(domain["term"].unique()):
        net = (
            domain[domain["term"] == term]["flux_in"] - domain[domain["term"] == term]["flux_out"]
        ).mean()
        if np.isfinite(net):
            out[term] = float(net)
    stations = run.table("timeseries")
    lakes = sorted(
        stations[
            (stations["variable"] == "stage") & stations["station_id"].str.startswith("lake:")
        ]["station_id"].unique()
    )
    if lakes:
        stage = stations[(stations["variable"] == "stage") & (stations["station_id"] == lakes[0])]
        out["stage_mean"] = float(stage["value"].mean())
    data = run.dataset()
    stored = [
        v for v in data.variables if v.startswith("concentration") and "solute" in data[v].attrs
    ]
    if stored:
        out["concentration_mean"] = float(
            np.nanmean(np.asarray(data[stored[0]].values, dtype="float64"))
        )
    if "particle_tracks" in run.tables():
        from hydromodpy.figures.particles import residence_times_table

        out["travel_time_median"] = float(residence_times_table(run).attrs["median_s"])
    return out


def kind_of(name: str) -> str:
    """`count`, `head` or `flow`: the tolerance class of one number."""
    if name in ("cells", "steps"):
        return "count"
    if name.startswith(("head_", "wtd_")) or name == "stage_mean":
        return "head"
    return "flow"


def unit_of(name: str) -> str:
    """The unit of one number; a budget term takes the unit of the table `budgets`."""
    return UNITS.get(name, "m3/s")


def tolerance_of(name: str, expected: float, project: dict) -> tuple[float, str]:
    """The tolerance of one number against its frozen value, and how to say it."""
    kind = kind_of(name)
    if kind == "count":
        return 0.0, "exact"
    if kind == "head":
        numbers = project["numbers"]
        head_range = numbers["head_max"]["value"] - numbers["head_min"]["value"]
        atol = max(HEAD_ATOL_M, HEAD_RANGE_RTOL * head_range)
        return atol, f"{atol:.4g} m (1 cm or 1e-3 of the head range {head_range:.4g} m)"
    return FLOW_RTOL * abs(expected) + FLOW_ATOL, f"{FLOW_RTOL:g} relative (+{FLOW_ATOL:g})"


def check(project_name: str, found: dict[str, float], frozen: dict) -> list[str]:
    """One sentence per number the run does not keep, naming it, its two values and its tolerance."""
    project = frozen["projects"][project_name]
    failures = [
        f"{project_name} {name}: the run gives {found[name]:.10g} and signatures.json has no such number"
        for name in sorted(set(found) - set(project["numbers"]))
    ]
    for name, entry in project["numbers"].items():
        if name not in found:
            failures.append(
                f"{project_name} {name}: the run gives no such number, expected {entry['value']} {entry['unit']}"
            )
            continue
        expected, got = entry["value"], found[name]
        tol, how = tolerance_of(name, expected, project)
        ok = got == expected if kind_of(name) == "count" else abs(got - expected) <= tol
        if not ok:
            failures.append(
                f"{project_name} {name}: expected {expected:.10g} {entry['unit']} "
                f"(signatures.json, {entry['from']}), the run gives {got:.10g}, tolerance {how}"
            )
    return failures


def load() -> dict:
    """The frozen signatures."""
    return json.loads(SIGNATURES.read_text(encoding="utf-8"))


def dump(signatures: dict) -> None:
    """Write `signatures.json`, projects and numbers sorted, one line per number."""
    text = json.dumps(signatures, indent=1, sort_keys=True)
    SIGNATURES.write_text(text + "\n", encoding="utf-8")


# -- the projects of the family, and where their v2 numbers live in the oracle ---------------

CASES = {
    "mf6_transient": {
        "oracle_case": "projects/regression_fast_mf6/example_12_launcher_fast",
        "whitebox": False,
    },
    "nwt_transient": {
        "oracle_case": "projects/regression_fast_nwt/example_12_launcher_fast",
        "whitebox": False,
    },
    "boussinesq_steady": {
        "oracle_case": "projects/regression_fast_boussinesq/simulation_regression_fast_boussinesq",
        "whitebox": False,
    },
    "lake_island_voronoi": {
        "oracle_case": "projects/lake_island/a6_lake_and_wall",
        "whitebox": False,
    },
    "sfr_lake_mover": {
        "oracle_case": "projects/sfr_cheze_e2e/sfr_cheze_e2e_",
        "whitebox": True,  # the stream network is drawn from the DEM, which drives Whitebox
    },
    "gwt_island": {"oracle_case": "projects/island_gwt/gwt", "whitebox": False},
    "prt_island": {"oracle_case": "projects/transport_mf6_prt/mf6_prt", "whitebox": False},
    "soil_basin": {"oracle_case": "projects/soil_e2e/soil_replay", "whitebox": False},
}
"""One entry per project of `projects/`: the oracle case that holds its v2 numbers, and whether
the project drives the Whitebox native binding (run it alone, never under xdist)."""
