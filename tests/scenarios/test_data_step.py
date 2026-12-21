"""The data step of a run loads its planned variables, offline, as the v2 loader did.

Each oracle case is built with the shared `site_grid` helper (the v2 project copied to
a scratch folder), and its raw v2 data folder is copied beside it, so the cache writes
of the sources stay in the scratch and never in the oracle. `data_of` then runs with
a Call that allows no host: any source that would touch the network is refused before
it runs. The list of loaded variables is checked, and for two variables of each case
the loaded values are compared with the numbers the v2 loader returned on the same
folder, computed once with the frozen v2 Python (first and last values, count, sum;
see the report of this lot).
"""

from __future__ import annotations

import dataclasses
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from pydantic import ValidationError

from hydromodpy.call import Bounds, Call
from hydromodpy.config.schema import SimulationOptions, data_class, project_class
from hydromodpy.pipeline.data import data_of
from hydromodpy.terrain.site import GeographicOptions

ORACLE = Path(
    "/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21/oracle/cases"
)
HELPERS = (
    "/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21/work/L03/shared"
)
RAW = Path("/home/bb/.cache/hmp-cible-oracle/runs/projects")

pytestmark = pytest.mark.skipif(
    not (ORACLE / "projects").is_dir() or not Path(HELPERS).is_dir(),
    reason="the oracle snapshots or the shared helpers are missing",
)

# The variables the step loads, in the v2 load order, and the two variables per case
# compared with the v2 loader: (first, last, count, sum) of the values, computed once
# with the frozen v2 Python on the same data folder.
CASES = {
    ("lake_island", "a6_lake_and_wall"): dict(
        data=RAW / "lake_island/data",
        variables=["oceanic", "lake_geometry", "lake_abacus", "lake_bathymetry"],
        oracle={
            "oceanic": dict(first=0.0, last=0.0, count=90, sum=0.0),
            "lake_bathymetry": dict(first=9.95, last=9.95, count=99, sum=972.3250000000002),
        },
    ),
    ("cheze_valley", "cheze_valley"): dict(
        data=RAW / "cheze_valley/data",
        variables=["lake_geometry", "lake_abacus"],
        oracle={
            "lake_abacus": dict(first=91.0, last=40000.0, count=15, sum=1000475.0),
            "lake_geometry": dict(first=40000.0, last=40000.0, count=1, sum=40000.0),
        },
    ),
    ("soil_e2e", "soil_replay"): dict(
        data=RAW / "soil_e2e/basetemp/test_a_soil_run_replays_from_i0/ws/data",
        variables=["precipitation", "etp"],
        oracle={
            "precipitation": dict(
                first=3.6918110415260763, last=1.9643112931168802, count=400, sum=1588.420638687273
            ),
            "etp": dict(first=2.0, last=2.1564344650402307, count=400, sum=850.8248189446988),
        },
    ),
    ("example_04", "nancon_intermittence_mf6"): dict(
        data=RAW / "example_04/data",
        variables=["dem", "hydrography", "hydrometry", "recharge", "runoff"],
        oracle={
            "hydrometry": dict(first=1.275, last=0.687, count=14604, sum=9632.429),
            "recharge": dict(
                first=2.4684164979176884, last=2.747220106490747, count=36, sum=35.83457554280366
            ),
        },
    ),
}


def config_of(doc):
    """The ProjectConfig when the file validates, else the typed data/simulation/geographic
    sections beside the raw domain and flow dicts (their lots are still porting them)."""
    if not isinstance(doc, dict):
        return doc
    try:
        return project_class().model_validate(doc)
    except ValidationError:
        return SimpleNamespace(
            data=data_class().model_validate(doc.get("data", {})),
            geographic=GeographicOptions.model_validate(doc["geographic"]),
            simulation=SimulationOptions.model_validate(doc.get("simulation", {})),
            domain=doc.get("domain", {}),
            flow=doc.get("flow", {}),
            site=doc.get("site", {}),
        )


def build(case: str, run: str, scratch: Path):
    """The site of the oracle case, its config and an offline call over a copy of its data."""
    sys.path.insert(0, HELPERS)
    from site_grid import site_and_grid

    project = scratch / "project"
    site, _grid, config, _folder = site_and_grid(f"projects/{case}", run, project)
    shutil.copytree(CASES[(case, run)]["data"], scratch / "data")
    call = dataclasses.replace(
        Call.local(project, data_root=scratch), bounds=Bounds(hosts=frozenset())
    )
    return site, config_of(config), call


def numbers(loaded) -> tuple[float, float, int, float]:
    """First and last values, count and sum of what a variable loaded."""
    arrs = []
    for record in loaded.records:
        arrs.append(np.asarray(record.values, dtype=float))
    for raster in loaded.rasters:
        arrs.append(np.asarray(raster.values, dtype=float).ravel())
    for dataset in loaded.fields:
        for name in dataset.data_vars:
            arrs.append(np.asarray(dataset[name], dtype=float).ravel())
    if loaded.features is not None and not arrs:
        frame = loaded.features
        if hasattr(frame, "geometry"):
            arrs.append(np.asarray(frame.geometry.area, dtype=float))
        else:
            arrs.append(frame.select_dtypes("number").to_numpy(dtype=float).ravel())
    assert arrs, "the variable loaded nothing numeric"
    arr = np.concatenate(arrs)
    arr = arr[~np.isnan(arr)]
    return float(arr[0]), float(arr[-1]), int(arr.size), float(arr.sum())


@pytest.mark.parametrize(("case", "run"), sorted(CASES))
def test_the_data_step_loads_the_planned_variables(case, run, scratch):
    site, config, call = build(case, run, scratch)
    step = data_of(config, site, call)
    assert list(step.loaded) == CASES[(case, run)]["variables"]
    assert step.plan.types[: len(CASES[(case, run)]["variables"])] == tuple(
        CASES[(case, run)]["variables"]
    )
    for variable, expected in CASES[(case, run)]["oracle"].items():
        first, last, count, total = numbers(step.loaded[variable])
        assert count == expected["count"], variable
        assert first == pytest.approx(expected["first"], rel=1e-12), variable
        assert last == pytest.approx(expected["last"], rel=1e-12), variable
        assert total == pytest.approx(expected["sum"], rel=1e-12), variable


def test_an_inferred_variable_without_its_section_is_dropped_with_a_warning(scratch):
    """lake_island infers lake_inflow and lake_withdrawal from its lake, and writes no
    section for them: the run goes on without them, with a warning that names them."""
    site, config, call = build("lake_island", "a6_lake_and_wall", scratch)
    step = data_of(config, site, call)
    assert "lake_inflow" in step.plan.inferred and "lake_withdrawal" in step.plan.inferred
    assert "lake_inflow" not in step.loaded and "lake_withdrawal" not in step.loaded
    assert any("lake_inflow" in note for note in step.warnings)
    assert any("lake_withdrawal" in note for note in step.warnings)


def test_an_offline_call_never_asks_the_gauge_area(scratch):
    """example_04 names a gauge, but the call allows no host: check_gauge_area is
    skipped and returns no warning."""
    site, config, call = build("example_04", "nancon_intermittence_mf6", scratch)
    step = data_of(config, site, call)
    assert step.warnings == ()
