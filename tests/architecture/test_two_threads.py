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

from hydromodpy.pipeline.run import run_file

# The small reservoir project of the oracle: a flat 31 x 31 site, twenty daily steps.
PROJECT = """\
export = []

[workflow]
mode = "simulation"

[site]
name = "basin"

[geographic]
source_mode = "synthetic"

[geographic.synthetic]
case_id = "basin"

[geographic.synthetic.grid]
length_x = 610.0
length_y = 610.0
nx = 31
ny = 31

[geographic.synthetic.topography]
kind = "flat"
base_elevation = 100.0

[domain]

[data]
types = ["recharge"]

[[data.recharge.sources]]
source = "synthetic"
values = [1.5]

[flow]
flow_regime = "transient"
first_period_steady = true
param_list = []

[flow.param]

[flow.bc]

[flow.ic.h]
description = "Initial condition 'h'"
kind = "steady_state"
source = "mean_recharge"
recharge_statistic = "time_mean"
boundary_condition_policy = "first_period"

[flow.sinks_sources.recharge]
enabled = true

[transport]

[simulation]
name = "basin"

[simulation.time]
start_datetime = 2003-01-01 00:00:00
end_datetime = 2003-01-20 00:00:00
step_value = 1
step_unit = "day"
coverage_policy = "ignore"

[[simulation.process]]
id = "flow_main"
kind = "flow"
solvers = ["linear_reservoir"]

[simulation.results]
keep_solver_files = true

[simulation.results.persistence]
field_precision = "exact"

[solver]
backend = "linear_reservoir"

[solver.linear_reservoir]
time_constant = 30.0

[display]
enabled = false

[observation]

[mesh]
engine = "catchment"
"""

# A small MODFLOW 6 project: a 40 x 5 strip between two fixed heads.
MF6 = (
    Path(__file__).parents[1] / "scenarios" / "projects" / "dupuit_fixed_head_1d.toml"
).read_text()

PROJECTS = {"linear_reservoir": PROJECT, "modflow6": MF6}

# Columns that differ between two runs by construction (their id, their clock).
VOLATILE = {"sim_id", "valid_from"}


def tables_of(folder: Path) -> dict[str, pd.DataFrame]:
    out = {}
    for path in sorted((folder / "tables.parquet").glob("*.parquet")):
        frame = pd.read_parquet(path)
        out[path.stem] = frame.drop(columns=[c for c in VOLATILE if c in frame.columns])
    return out


def process_state() -> dict:
    """What rule 15 forbids a run to change in its process."""
    return {
        "cwd": os.getcwd(),
        "environ": dict(os.environ),
        "warnings": list(warnings.filters),
        "signals": {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)},
        "loggers": sorted(logging.root.manager.loggerDict),
        "root_handlers": list(logging.root.handlers),
    }


@pytest.mark.parametrize("solver", sorted(PROJECTS))
def test_two_threads_give_equal_tables(scratch, solver):
    # flopy appends its bin folder to PATH when first imported (flopy/mbase.py), once per
    # process and before any run. rasterio sets the GDAL and PROJ certificate paths and
    # geopandas its warning filters the same way. These imports are not a run, so they
    # happen before the snapshot.
    import flopy  # noqa: F401
    import geopandas  # noqa: F401
    import rasterio  # noqa: F401
    import rasterio.features  # noqa: F401
    import zarr  # noqa: F401

    before = process_state()
    results, errors = {}, {}
    projects = {}
    for tag in ("a", "b"):
        folder = scratch / tag
        folder.mkdir()
        (folder / "project.toml").write_text(PROJECTS[solver])
        projects[tag] = folder / "project.toml"
    gate = threading.Barrier(2)

    def work(tag: str) -> None:
        try:
            gate.wait(timeout=60)
            results[tag] = run_file(projects[tag])
        except BaseException as error:  # noqa: BLE001 - reported below
            errors[tag] = error

    threads = [threading.Thread(target=work, args=(t,)) for t in projects]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=300)
    assert errors == {}
    assert results.keys() == {"a", "b"}
    assert results["a"].folder != results["b"].folder
    for tag in results:  # the kept solver files sit in the run folder of their own thread
        kept = results[tag].sim.folder
        assert kept is None or results[tag].folder in kept.parents
    after = process_state()
    for key in before:  # rule 15: cwd, environment, filters, signals and loggers unchanged
        assert after[key] == before[key], key
    a, b = tables_of(results["a"].folder), tables_of(results["b"].folder)
    assert a.keys() == b.keys() and a
    for name in a:
        assert len(a[name]) > 0, name
        pd.testing.assert_frame_equal(a[name], b[name], obj=name)


def test_the_two_runs_stay_in_their_own_folder(scratch):
    for tag in ("a", "b"):
        (scratch / tag).mkdir()
        (scratch / tag / "project.toml").write_text(PROJECT)
    one = run_file(scratch / "a" / "project.toml")
    assert scratch / "a" in one.folder.parents
    assert not (scratch / "b" / "runs").exists()


def test_eight_threads_claim_eight_folders_of_one_name(scratch):
    from hydromodpy.runs.record import claim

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
