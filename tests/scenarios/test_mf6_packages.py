"""What MODFLOW 6 writes from the Model: a head or a conductance per period, and K33."""

from __future__ import annotations

import dataclasses
import re
import shutil
from pathlib import Path

import numpy as np

from hydromodpy.call import Call
from hydromodpy.config.load import load
from hydromodpy.model.boundaries import Drain, FixedHead
from hydromodpy.pipeline.data import data_of
from hydromodpy.pipeline.mesh import mesh_of
from hydromodpy.pipeline.run import model_of, run_file, solver_of
from hydromodpy.pipeline.site import site_of
from hydromodpy.solvers import solve

PROJECTS = Path(__file__).parent / "projects"


def built(scratch: Path, project: str):
    shutil.copy(PROJECTS / project, scratch / "project.toml")
    config = load(scratch / "project.toml")
    call = Call.local(scratch)
    site = site_of(config.geographic, config.data, call)
    grid = mesh_of(config.mesh, config.geographic, site, call)
    name, options = solver_of(config)
    model = model_of(config, call, site, grid, name, options, data_of(config, site, call))
    return model, name, options, call


def periods(path: Path) -> dict[int, list[list[float]]]:
    """The rows of each BEGIN PERIOD block of a list package file, 1-based as MF6 writes them."""
    out: dict[int, list[list[float]]] = {}
    current = None
    for line in path.read_text().splitlines():
        found = re.match(r"\s*BEGIN period\s+(\d+)", line, re.IGNORECASE)
        if found:
            current = out.setdefault(int(found.group(1)), [])
        elif re.match(r"\s*END period", line, re.IGNORECASE):
            current = None
        elif current is not None and line.strip():
            current.append([float(x) for x in line.split()])
    return out


def test_a_head_and_a_conductance_that_change_get_their_own_period(scratch):
    model, name, options, call = built(scratch, "island_transient.toml")
    assert model.time.ends.size == 3
    cells = np.flatnonzero(np.asarray(model.column.idomain)[0] > 0)[:4]
    head = FixedHead(
        "west_side",
        "west",
        np.zeros(2, dtype=np.int64),
        cells[:2],
        np.array([[1.0, 1.0], [1.0, 1.0], [2.0, 2.5]]),
    )
    drain = Drain(
        np.zeros(2, dtype=np.int64),
        cells[2:],
        np.zeros(2),
        np.array([[1e-3, 1e-3], [3e-3, 3e-3]]),
        np.array([0, 2]),
    )
    model = dataclasses.replace(model, boundaries=(head, drain), recharge_deficit=None)
    sim = solve(model, name, options, call, build_only=True)
    chd = periods(next(Path(sim.folder).glob("*.chd")))
    drn = periods(next(Path(sim.folder).glob("*.drn")))
    assert sorted(chd) == [1, 3]
    assert [row[-1] for row in chd[1]] == [1.0, 1.0]
    assert [row[-1] for row in chd[3]] == [2.0, 2.5]
    assert sorted(drn) == [1, 3]
    assert [row[-1] for row in drn[1]] == [1e-3, 1e-3]
    assert [row[-1] for row in drn[3]] == [3e-3, 3e-3]


def test_a_hypothesis_on_k_moves_the_vertical_conductivity(scratch):
    model, name, options, call = built(scratch, "demo_mf6.toml")
    assert model.K33 is None
    other = dataclasses.replace(model, K=np.full_like(model.K, 2e-4))
    sim = solve(other, name, options, call, build_only=True)
    flow = np.load(next(Path(sim.folder).glob("*.flow_properties.npz")))
    vka = options.process_specific.vka
    np.testing.assert_array_equal(
        flow["hydraulic_conductivity_k33"], np.full_like(model.K, 2e-4 / vka)
    )


def test_a_declared_vertical_conductivity_is_written_as_it_is(scratch):
    model, name, options, call = built(scratch, "demo_mf6.toml")
    kv = np.full_like(model.K, 1e-9)
    sim = solve(dataclasses.replace(model, K33=kv), name, options, call, build_only=True)
    flow = np.load(next(Path(sim.folder).glob("*.flow_properties.npz")))
    np.testing.assert_array_equal(flow["hydraulic_conductivity_k33"], kv)


def test_a_disabled_barrier_is_never_read(scratch):
    shutil.copy(PROJECTS / "demo_mf6.toml", scratch / "project.toml")
    sets = (
        "flow.sinks_sources.flow_barriers.b1.enabled=false",
        'flow.sinks_sources.flow_barriers.b1.line_path="no_such_file.csv"',
        "flow.sinks_sources.flow_barriers.b1.base_elevation=0.0",
        "flow.sinks_sources.flow_barriers.b1.hydchr=1e-9",
    )
    result = run_file(scratch / "project.toml", sets=sets)
    assert result.model.barriers == ()
