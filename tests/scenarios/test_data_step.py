"""The data step of a run loads its planned variables, offline, and stamps what it loaded.

Each case is built with the shared `site_grid` helper over a scratch project, and its raw
data folder is linked beside it with `symlinks=True`: the DEM cache of the raw folder is
reached through absolute symlinks, so a run writes only its own new files, under 100 MB.
The project file is read through the options classes, and `data_of` then runs with a Call
that allows no host, so any source that would touch the network is refused before it runs.

The laws checked per case: the planned variables load in order, every answer carries a
provenance whose digest is the checksum of the bytes read, the units are the internal SI
ones, a dated series covers the run window, a chronicle read from a file has as many
samples as its file has data rows, the stations that load lie in the watershed, and a
lake abacus is monotone.
"""

from __future__ import annotations

import dataclasses
import shutil
import sys
import warnings
from datetime import datetime
from pathlib import Path

import numpy as np
import pytest

from hydromodpy.call import Bounds, Call
from hydromodpy.config.schema import project_class
from hydromodpy.data.source import INTERNAL_UNIT
from hydromodpy.io import sha256_file
from hydromodpy.pipeline.data import data_of

SNAPSHOTS = Path(
    "/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21/oracle/cases/projects"
)
HELPERS = (
    "/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21/work/L03/shared"
)
RAW = Path("/home/bb/.cache/hmp-cible-oracle/runs/projects")

# Keys the project schema does not model yet, removed before validation.
UNMODELLED = (
    ("metrics",),
    ("site", "label"),
    ("site", "gauge"),
    ("site", "uri"),
    ("calibration",),
    ("workspace",),
)

pytestmark = pytest.mark.skipif(
    not (SNAPSHOTS / "lake_island").is_dir() or not Path(HELPERS).is_dir(),
    reason="the reference snapshots or the shared helpers are missing",
)

# The variables the step loads, in order. `dated` are the ones with a time axis that must
# cover the run window, `chronicles` the ones read from one CSV whose data rows must equal
# the sample count, `stations` the one whose loaded stations must lie in the watershed.
CASES = {
    ("lake_island", "a6_lake_and_wall"): dict(
        data=RAW / "lake_island/data",
        variables=["oceanic", "lake_geometry", "lake_abacus", "lake_bathymetry"],
        dated=["oceanic"],
        chronicles=[],
        stations=[],
        abacus=["lake_abacus"],
    ),
    ("cheze_valley", "cheze_valley"): dict(
        data=RAW / "cheze_valley/data",
        variables=["lake_geometry", "lake_abacus"],
        dated=[],
        chronicles=[],
        stations=[],
        abacus=["lake_abacus"],
    ),
    ("soil_e2e", "soil_replay"): dict(
        data=RAW / "soil_e2e/basetemp/test_a_soil_run_replays_from_i0/ws/data",
        variables=["precipitation", "etp"],
        dated=["precipitation", "etp"],
        chronicles=[],
        stations=[],
        abacus=[],
    ),
    ("example_04", "nancon_intermittence_mf6"): dict(
        data=RAW / "example_04/data",
        variables=["dem", "hydrography", "hydrometry", "recharge", "runoff"],
        dated=["hydrometry", "recharge", "runoff"],
        chronicles=["hydrometry", "recharge", "runoff"],
        stations=["hydrometry"],
        abacus=[],
    ),
}


def config_of(doc):
    """The ProjectConfig of the case: the shared helper gives it validated when the file
    has no unmodelled key, else the raw TOML dict, stripped of those keys and validated."""
    if not isinstance(doc, dict):
        return doc
    for path in UNMODELLED:
        node = doc
        for key in path[:-1]:
            node = node.get(key, {}) if isinstance(node, dict) else {}
        if isinstance(node, dict) and path[-1] in node:
            del node[path[-1]]
    return project_class().model_validate(doc)


def build(case: str, run: str, scratch: Path):
    """The site of the case, its config and an offline call over a linked copy of its data."""
    sys.path.insert(0, HELPERS)
    from site_grid import site_and_grid

    project = scratch / "project"
    site, _grid, config, _folder = site_and_grid(f"projects/{case}", run, project)
    # symlinks=True keeps the DEM cache where it lies: the run copies only the small files
    shutil.copytree(CASES[(case, run)]["data"], scratch / "data", symlinks=True)
    call = dataclasses.replace(
        Call.local(project, data_root=scratch), bounds=Bounds(hosts=frozenset())
    )
    return site, config_of(config), call


def window_of(config) -> tuple[datetime, datetime]:
    """The run window of the case, from its [simulation.time] section."""
    time = config.simulation.time
    return time.start_datetime, time.end_datetime


def source_path(config, variable: str, scratch: Path) -> Path:
    """The file the first source of a variable reads, resolved as the data step resolves it."""
    entry = getattr(config.data, variable).sources[0]
    given = str(entry.path)
    if given.startswith("workspace:"):
        return scratch / "data" / variable / given[len("workspace:") :]
    path = Path(given)
    return path if path.is_absolute() else scratch / "project" / path


def data_rows(path: Path) -> int:
    """The data rows of a chronicle CSV: its lines without the header."""
    with path.open() as stream:
        return sum(1 for _ in stream) - 1


def carries_data(loaded) -> bool:
    return bool(
        loaded.records
        or loaded.rasters
        or loaded.fields
        or loaded.files
        or loaded.features is not None
    )


@pytest.mark.parametrize(("case", "run"), sorted(CASES))
def test_the_data_step_loads_the_planned_variables(case, run, scratch):
    site, config, call = build(case, run, scratch)
    step = data_of(config, site, call)
    spec = CASES[(case, run)]
    assert list(step.loaded) == spec["variables"]
    assert step.plan.types[: len(spec["variables"])] == tuple(spec["variables"])

    start, end = window_of(config)
    for variable, loaded in step.loaded.items():
        if variable == "dem" or not carries_data(loaded):
            continue
        # provenance: one entry per file, hashed as the bytes are read
        assert loaded.provenance, variable
        for one in loaded.provenance:
            assert one.source == f"{variable}_" or one.source.startswith(f"{variable}_")
            if one.path is not None:
                assert one.path.is_file() and one.sha256 == sha256_file(one.path)
        # the units are the internal SI ones
        for rec in loaded.records:
            assert rec.unit == INTERNAL_UNIT[variable], variable
        for ds in loaded.fields:
            for name in ds.data_vars:
                assert ds[name].attrs["units"] == INTERNAL_UNIT[variable], variable
        # a dated series covers the run window, one sampling step before its first stamp
        if variable in spec["dated"]:
            spans = [np.asarray(rec.stamps) for rec in loaded.records]
            spans += [np.asarray(ds["time"].values) for ds in loaded.fields if "time" in ds.coords]
            assert spans, variable
            for stamps in spans:
                step = np.diff(stamps).max() if stamps.size > 1 else np.timedelta64(0, "s")
                assert stamps.min() - step <= np.datetime64(start), variable
                assert stamps.max() >= np.datetime64(end), variable
        # a chronicle read from a file has as many samples as its file has rows
        if variable in spec["chronicles"]:
            rows = data_rows(source_path(config, variable, scratch))
            for rec in loaded.records:
                assert rec.stamps.size == rows, variable
        # the stations that load lie in the watershed
        if variable in spec["stations"]:
            from pyproj import Transformer
            from shapely.geometry import Point

            watershed = site.polygons["watershed"]
            for rec in loaded.records:
                assert rec.x is not None, variable
                x, y = rec.x, rec.y
                if rec.crs and rec.crs != site.crs:
                    x, y = Transformer.from_crs(rec.crs, site.crs, always_xy=True).transform(x, y)
                assert watershed.intersects(Point(x, y)), (variable, rec.station_id)
        # a lake abacus is monotone: the stage rises, the volume and area never fall
        if variable in spec["abacus"]:
            frame = loaded.features
            stage = frame["stage"].to_numpy(dtype=float)
            assert np.all(np.diff(stage) > 0), variable
            for column in ("volume", "sarea"):
                values = frame[column].to_numpy(dtype=float)
                assert np.all(np.diff(values) >= 0), (variable, column)
            assert len(frame) == data_rows(source_path(config, variable, scratch))


def test_an_inferred_variable_without_its_section_is_dropped_with_a_warning(scratch):
    """lake_island infers lake_inflow and lake_withdrawal from its lake, and writes no
    section for them: the run goes on without them, with a warning that names them."""
    site, config, call = build("lake_island", "a6_lake_and_wall", scratch)
    with pytest.warns(UserWarning) as caught:
        step = data_of(config, site, call)
    notes = [str(w.message) for w in caught]
    assert "lake_inflow" in step.plan.inferred and "lake_withdrawal" in step.plan.inferred
    assert "lake_inflow" not in step.loaded and "lake_withdrawal" not in step.loaded
    assert any("lake_inflow" in note for note in notes)
    assert any("lake_withdrawal" in note for note in notes)


def test_an_offline_call_never_asks_the_gauge_area(scratch):
    """example_04 names a gauge, but the call allows no host: check_gauge_area is
    skipped and returns no warning."""
    site, config, call = build("example_04", "nancon_intermittence_mf6", scratch)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        data_of(config, site, call)
