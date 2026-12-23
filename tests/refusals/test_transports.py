"""Refusals of the transports, one input per row: the error class and its code.

The configuration rows are refused by `load` alone, before any solver runs: a [solver] or a
[transport.<label>] that names no solver, or a key the options class does not have. The build
rows solve (or build) one small flow first, then refuse what `solve` refuses when it plays
the transport behind it.
"""

from __future__ import annotations

import dataclasses
import types
from pathlib import Path

import numpy as np
import pytest
from pydantic import BaseModel, ConfigDict

from hydromodpy.call import Call
from hydromodpy.config.load import load
from hydromodpy.errors import ConfigError, SolverError
from hydromodpy.grid import Grid
from hydromodpy.mesh.regular import quad_grid
from hydromodpy.model import Model
from hydromodpy.model.boundaries import FixedHead
from hydromodpy.model.column import Column
from hydromodpy.model.initial import HeadRule
from hydromodpy.solvers import SOLVERS, TRANSPORTS, solve
from hydromodpy.solvers.modflow6 import flow as mf6
from hydromodpy.solvers.modflow6 import solute as mf6_gwt
from hydromodpy.solvers.modflow_nwt import flow as nwt
from hydromodpy.time import TimeAxis

START = np.datetime64("2003-01-01T00:00:00", "s")

SITE = "[site]\nsynthetic = { size = [100.0, 100.0], cells = [5, 5] }\n\n"


def write_project(scratch: Path, extra: str) -> Path:
    """A minimal project: a synthetic site plus the given sections."""
    project = scratch / "project.toml"
    project.write_text(SITE + extra, encoding="utf-8")
    return project


# --- the configuration, refused by `load` before any solver runs ---------------------------


@pytest.mark.parametrize(
    ("extra", "words"),
    [
        ('[solver]\nname = "nope"\n', "'nope'"),
        (
            '[transport.NO3]\nsolver = "modflow6"\n',
            "'modflow6'",
        ),
        (
            '[transport.NO3]\nsolver = "nope"\n',
            "'nope'",
        ),
        (
            '[transport.NO3]\nsolver = "mt3dms"\nno_such_key_xyz = 1\n',
            "no_such_key_xyz",
        ),
        (
            '[transport.NO3]\nsolver = "modflow6_gwt"\ndecay_rate = 0.5\n',
            "write the unit",
        ),
        (
            '[transport.particles]\nsolver = "modflow6_prt"\nrelease_times = [10.0]\n',
            "write the unit",
        ),
    ],
)
def test_a_broken_transport_setup_is_refused_at_load(extra, words, scratch):
    project = write_project(scratch, extra)
    with pytest.raises(ConfigError) as caught:
        load(project)
    assert caught.value.code == "E101"
    assert words in str(caught.value)


def test_a_transport_section_loads_with_its_label(scratch):
    project = write_project(
        scratch,
        '[solver]\nname = "modflow6"\n\n[transport.NO3]\nsolver = "modflow6_gwt"\n'
        "porosity = 0.2\nrecharge_concentration = 0.05\n",
    )
    config = load(project)
    assert config.solver.name == "modflow6"
    assert config.transport["NO3"].solver == "modflow6_gwt"
    assert config.transport["NO3"].porosity == 0.2


@pytest.mark.parametrize("name", sorted(set(TRANSPORTS) - set(SOLVERS)))
def test_a_transport_named_without_its_flow_says_what_is_missing(name, scratch):
    model = small_model()
    with pytest.raises(SolverError, match=r"upstream=\(sim,\)") as caught:
        solve(model, name, TRANSPORTS[name].Options(), Call.local(scratch))
    assert caught.value.code == "E407"


# --- the transport behind its flow, refused by `solve` --------------------------------------


def small_model(**changes) -> Model:
    """A flat five-cell strip of 5 m, K = 1e-4 m/s, held at 9 m on its west cell."""
    vertices, cells = quad_grid(1, 5, 10.0, 10.0, 0.0, 0.0)
    grid = Grid(
        vertices=vertices,
        cells=cells,
        centres=vertices[cells].mean(axis=1),
        engine="regular",
        shape=(1, 5),
        crs="EPSG:2154",
    )
    n = 5
    model = Model(
        grid=grid,
        column=Column(
            ground=np.full(n, 10.0),
            top=np.full(n, 10.0),
            botm=np.full((1, n), 5.0),
            idomain=np.ones((1, n), dtype=np.int32),
        ),
        ground=np.full(n, 10.0),
        K=np.full((1, n), 1e-4),
        K33=None,
        Sy=np.full((1, n), 0.1),
        Ss=np.full((1, n), 1e-5),
        time=TimeAxis(
            start=START,
            ends=np.array([START + np.timedelta64(1, "D")], dtype="datetime64[s]"),
            steady=np.array([False]),
            nstp=np.ones(1, dtype=np.int64),
            tsmult=np.ones(1),
        ),
        recharge=np.full((1, n), 1e-8),
        initial=HeadRule("top"),
        boundaries=(
            FixedHead(
                "west", "west", np.zeros(1, dtype=np.int64), np.array([0]), np.array([[9.0]])
            ),
        ),
    )
    return dataclasses.replace(model, **changes) if changes else model


def built_flow(scratch: Path, name: str = "modflow6"):
    """A small strip and its built (not run) flow, the one a transport follows."""
    model = small_model()
    options = mf6.Options() if name == "modflow6" else nwt.Options()
    flow = solve(model, name, options, Call.local(scratch / f"flow_{name}"), build_only=True)
    return model, flow, Call.local(scratch)


def plugin_transport(requires) -> types.ModuleType:
    """A transport module written in the test, with the REQUIRES it is given."""
    plugin = types.ModuleType("plugin_transport")

    class Options(BaseModel):
        model_config = ConfigDict(extra="forbid")

    plugin.KIND = "transport"
    plugin.REQUIRES = requires
    plugin.SUPPORTS = frozenset()
    plugin.MESHES = frozenset({"regular"})
    plugin.COLUMN = None
    plugin.MUTABLE = frozenset()
    plugin.WRITES = ("idomain",)
    plugin.Options = Options
    plugin.build = lambda *a, **k: None
    plugin.run = lambda sim, on_step=None: sim
    plugin.read = lambda sim, store, keep=None: None
    return plugin


@pytest.mark.parametrize(
    ("row", "code", "words"),
    [
        ("no_flow", "E407", "got 0"),
        ("wrong_flow", "E407", "not of modflow_nwt"),
        ("lacks_face_flow", "E407", "face_flow"),
        ("two_flows", "E407", "got 2"),
        (
            "recharge_concentration_length",
            "E405",
            "recharge_concentration has 3 values for 1 periods",
        ),
        ("no_porosity_sy_zero", "E405", "needs the porosity"),
        ("flow_files_gone", "E406", "which are gone"),
    ],
)
def test_a_transport_behind_a_flow_it_cannot_read_is_refused(row, code, words, scratch):
    model, flow, call = built_flow(scratch, "modflow6")
    nwt_model, nwt_flow, nwt_call = built_flow(scratch / "nwt", "modflow_nwt")
    options = mf6_gwt.Options(porosity=0.2, recharge_concentration=0.05)
    if row == "no_flow":
        with pytest.raises(SolverError) as caught:
            solve(model, mf6_gwt, options, call)
    elif row == "wrong_flow":
        with pytest.raises(SolverError) as caught:
            solve(model, mf6_gwt, options, nwt_call, upstream=(nwt_flow,), build_only=True)
    elif row == "lacks_face_flow":
        plugin = plugin_transport((("field", "face_flow"),))
        with pytest.raises(SolverError) as caught:
            solve(model, plugin, plugin.Options(), nwt_call, upstream=(nwt_flow,), build_only=True)
    elif row == "two_flows":
        with pytest.raises(SolverError) as caught:
            solve(model, mf6_gwt, options, call, upstream=(flow, flow), build_only=True)
    elif row == "recharge_concentration_length":
        with pytest.raises(SolverError) as caught:
            solve(
                model,
                mf6_gwt,
                mf6_gwt.Options(porosity=0.2, recharge_concentration=[0.1, 0.2, 0.3]),
                call,
                upstream=(flow,),
                build_only=True,
            )
    elif row == "no_porosity_sy_zero":
        dry = dataclasses.replace(model, Sy=np.zeros_like(model.Sy))
        with pytest.raises(SolverError) as caught:
            solve(dry, mf6_gwt, mf6_gwt.Options(), call, upstream=(flow,), build_only=True)
    else:  # flow_files_gone: the folder of the flow holds no file anymore
        empty = scratch / "empty"
        empty.mkdir()
        gone = dataclasses.replace(flow, folder=empty)
        with pytest.raises(SolverError) as caught:
            solve(model, mf6_gwt, options, call, upstream=(gone,), build_only=True)
    assert caught.value.code == code
    assert words in str(caught.value)
