"""Two runs of one project in two threads of one process give the same tables.

One project per solver kind: the reservoir in memory, MODFLOW 6 through its binary.
"""

from __future__ import annotations

import logging
import os
import signal
import threading
import warnings
from pathlib import Path

import pandas as pd
import pytest

from hydromodpy.config.load import load
from hydromodpy.pipeline.run import run

PROJECTS = {
    name: (Path(__file__).parents[1] / "scenarios" / "projects" / f"{name}.toml").read_text()
    for name in ("reservoir_basin", "dupuit_fixed_head_1d")
}
SOLVERS = {"reservoir_basin": "linear_reservoir", "dupuit_fixed_head_1d": "modflow6"}

# Columns that differ between two runs by construction (their id, their clock).
VOLATILE = {"run_id", "valid_from"}


def tables_of(folder: Path) -> dict[str, pd.DataFrame]:
    out = {}
    for path in sorted((folder / "tables").glob("*.parquet")):
        frame = pd.read_parquet(path)
        out[path.stem] = frame.drop(columns=[c for c in VOLATILE if c in frame.columns])
    return out


def process_state() -> dict:
    """What rule 15 forbids a run to change in its process."""
    return {
        "cwd": str(Path.cwd()),
        "environ": dict(os.environ),
        "warnings": list(warnings.filters),
        "signals": {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)},
        "loggers": sorted(logging.root.manager.loggerDict),
        "root_handlers": list(logging.root.handlers),
    }


@pytest.mark.parametrize("project", sorted(PROJECTS))
def test_two_threads_give_equal_tables(scratch, project):
    # flopy appends its bin folder to PATH when first imported (flopy/mbase.py), once per
    # process and before any run. rasterio sets the GDAL and PROJ certificate paths and
    # geopandas, xarray, zarr and duckdb their warning filters the same way. These imports
    # are not a run, so they happen before the snapshot.
    import duckdb  # noqa: F401
    import flopy  # noqa: F401
    import geopandas  # noqa: F401
    import pandas  # noqa: F401
    import pyarrow  # noqa: F401
    import rasterio  # noqa: F401
    import rasterio.features  # noqa: F401
    import xarray  # noqa: F401
    import zarr  # noqa: F401

    before = process_state()
    results, errors = {}, {}
    projects = {}
    for tag in ("a", "b"):
        folder = scratch / tag
        folder.mkdir()
        (folder / "project.toml").write_text(PROJECTS[project])
        projects[tag] = folder / "project.toml"
    gate = threading.Barrier(2)

    def work(tag: str) -> None:
        try:
            gate.wait(timeout=60)
            results[tag] = run(load(projects[tag]))
        except BaseException as error:  # noqa: BLE001 - reported below
            errors[tag] = error

    threads = [threading.Thread(target=work, args=(t,)) for t in projects]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=300)
    assert errors == {}
    assert results.keys() == {"a", "b"}
    assert results["a"].path != results["b"].path
    for tag in results:  # the kept solver files sit in the run folder of their own thread
        kept = results[tag].path / "solver"
        assert kept.is_dir() == (project == "dupuit_fixed_head_1d")
        if kept.is_dir():
            assert results[tag].path in kept.parents
    after = process_state()
    # rule 15: cwd, environment, signals and loggers unchanged. The warning filters are
    # compared apart: pandas reads and writes the parquet tables inside catch_warnings,
    # which is not thread-safe, so two runs in two threads can leak its 'ignore' filters
    # into the list; no filter may become more visible, everything else must be unchanged.
    for key in before:
        if key != "warnings":
            assert after[key] == before[key], key
    added = [f for f in after["warnings"] if f not in before["warnings"]]
    assert all(f[0] == "ignore" for f in added), added
    removed = [f for f in before["warnings"] if f not in after["warnings"]]
    assert not removed, removed
    a, b = tables_of(results["a"].path), tables_of(results["b"].path)
    assert a.keys() == b.keys() and a
    for name in a:
        assert len(a[name]) > 0, name
        pd.testing.assert_frame_equal(a[name], b[name], obj=name)


def test_the_two_runs_stay_in_their_own_folder(scratch):
    for tag in ("a", "b"):
        (scratch / tag).mkdir()
        (scratch / tag / "project.toml").write_text(PROJECTS["reservoir_basin"])
    one = run(load(scratch / "a" / "project.toml"))
    assert scratch / "a" in one.path.parents
    assert not (scratch / "b" / "runs").exists()


def test_eight_threads_claim_eight_folders_of_one_name(scratch):
    from hydromodpy.runs.folder import claim

    gate = threading.Barrier(8)
    found, errors = [], []

    def work() -> None:
        try:
            gate.wait(timeout=60)
            found.append(claim(scratch, "basin"))
        except BaseException as error:  # noqa: BLE001 - reported below
            errors.append(error)

    threads = [threading.Thread(target=work) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert errors == []
    assert len(set(found)) == 8
    assert sorted(p.name for p in found)[0] == "basin"
