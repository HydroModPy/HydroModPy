"""Refusals of the MODFLOW-NWT solver, one input per row: error class and code.

The trait rows play `rules.refuse_the_traits_the_solver_ignores` with a model that asks for
one trait each. The build rows refuse what the NWT build refuses: a non-regular mesh, a
missing or NaN K, a pass-through cell, a constant head below the bottom of its cell.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path
from types import SimpleNamespace as NS

import numpy as np
import pytest

from hydromodpy.call import Call
from hydromodpy.errors import ConfigError, SolverError
from hydromodpy.grid import Grid
from hydromodpy.model import Model
from hydromodpy.model.boundaries import FixedHead
from hydromodpy.model.column import Column
from hydromodpy.model.initial import HeadRule
from hydromodpy.solvers import Request, rules
from hydromodpy.solvers.modflow_nwt import flow as nwt
from hydromodpy.solvers.rules import refuse_the_traits_the_solver_ignores
from hydromodpy.time import TimeAxis

REFUSED_TRAITS = (
    "cutoff_wall",
    "cyclic_start",
    "flow_barriers",
    "k_tensor",
    "lake",
    "pass_through",
    "prior_state",
    "sfr",
    "soil",
)


class AnyNS(NS):
    """A namespace that answers None to every attribute it does not hold."""

    def __getattr__(self, key):
        return None


def model_with(trait: str) -> AnyNS:
    """A model-shaped object that asks for exactly one trait the NWT ignores."""
    model = AnyNS(
        boundaries={},
        drain=None,
        lakes={},
        streams=(),
        initial=AnyNS(steady=None, cycles=None, run=None),
        recharge=np.ones(1),
        wells=(),
        barriers=(),
        soil=None,
        layers=AnyNS(surfaces=None, count=1, pinch_out="keep_min_thickness"),
    )
    if trait == "cutoff_wall":
        model.lakes = {"l1": NS(enabled=True, cutoff_wall=2.0)}
    elif trait == "cyclic_start":
        model.initial.cycles = NS()
    elif trait == "flow_barriers":
        model.barriers = (NS(),)
    elif trait == "k_tensor":
        model.K22 = 1e-5
    elif trait == "lake":
        model.lakes = {"l1": NS(enabled=True, cutoff_wall=None)}
    elif trait == "pass_through":
        model.layers = NS(surfaces=NS(), count=2, pinch_out="pass_through")
    elif trait == "prior_state":
        model.initial.run = NS()
    elif trait == "sfr":
        model.streams = (NS(),)
    elif trait == "soil":
        model.soil = NS()
    else:
        raise AssertionError(trait)
    return model


@pytest.mark.parametrize("trait", REFUSED_TRAITS)
def test_a_trait_the_nwt_ignores_is_refused(trait: str):
    with pytest.raises(SolverError) as caught:
        refuse_the_traits_the_solver_ignores(nwt.Options(), model_with(trait))
    assert caught.value.code == "E407"
    assert f"({trait})" in str(caught.value)


def test_the_rule_module_is_the_one_the_config_checks():
    assert "refuse_the_traits_the_solver_ignores" in rules.RULES


# -- the own refusals of the build, one row each -------------------------------------------


def grid_3x3() -> Grid:
    xs = [0.0, 10.0, 20.0, 30.0]
    ys = [0.0, 10.0, 20.0, 30.0]
    vertices = np.array([(x, y) for y in ys for x in xs], dtype=float)
    cells = np.array(
        [
            [r * 4 + c, r * 4 + c + 1, (r + 1) * 4 + c + 1, (r + 1) * 4 + c]
            for r in range(3)
            for c in range(3)
        ],
        dtype=np.int64,
    )
    return Grid(
        vertices=vertices,
        cells=cells,
        centres=vertices[cells].mean(axis=1),
        engine="regular",
        shape=(3, 3),
        crs="EPSG:2154",
    )


def small_model(**kwargs) -> Model:
    grid = grid_3x3()
    n = grid.n_cells
    t0 = np.datetime64("2003-01-01T00:00:00", "s")
    base = dict(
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
        Sy=np.full((1, n), 0.15),
        Ss=np.full((1, n), 1e-5),
        time=TimeAxis(
            start=t0,
            ends=np.array([t0 + np.timedelta64(1, "D")], dtype="datetime64[s]"),
            steady=np.array([False]),
            nstp=np.ones(1, dtype=np.int64),
            tsmult=np.ones(1),
        ),
        recharge=np.full((1, n), 1.0e-8),
        initial=HeadRule("top"),
    )
    base.update(kwargs)
    return Model(**base)


@pytest.mark.parametrize(
    ("change", "error", "code"),
    [
        (
            lambda m: dataclasses.replace(
                m, grid=dataclasses.replace(m.grid, engine="voronoi", shape=None)
            ),
            SolverError,
            "E407",
        ),
        (lambda m: dataclasses.replace(m, K=None), SolverError, "E405"),
        (
            lambda m: dataclasses.replace(m, K=np.full_like(m.K, np.nan)),
            SolverError,
            "E405",
        ),
        (
            lambda m: dataclasses.replace(
                m,
                column=dataclasses.replace(
                    m.column,
                    idomain=np.where(np.arange(9) == 4, -1, 1).reshape(1, 9).astype(np.int32),
                ),
            ),
            ConfigError,
            "E101",
        ),
    ],
)
def test_a_build_input_the_nwt_refuses(change, error, code, scratch):
    model = change(small_model())
    with pytest.raises(error) as caught:
        nwt.build(model, nwt.Options(), Call.local(scratch))
    assert caught.value.code == code


def test_a_constant_head_below_the_bottom_is_refused(scratch):
    side = FixedHead(
        name="west",
        where="west",
        layers=np.array([0, 0, 0], dtype=np.int64),
        cells=np.array([0, 3, 6], dtype=np.int64),
        head=np.full((1, 3), 1.0),  # below the 5 m bottom of every cell
    )
    model = small_model(boundaries=(side,))
    with pytest.raises(SolverError) as caught:
        nwt.build(model, nwt.Options(), Call.local(scratch))
    assert caught.value.code == "E405"


def test_a_time_limit_without_a_unit_is_refused():
    with pytest.raises(Exception, match="write the unit"):
        nwt.Options(time_limit=7200.0)


# -- the refusals of the run and of observe, one row each -----------------------------------


def sim_with_exe(scratch, exe):
    """A built small-model Sim whose binary is `exe`, run without the real mfnwt."""
    sim = nwt.build(small_model(), nwt.Options(), Call.local(scratch))
    sim.native["exe"] = exe
    return sim


def test_a_missing_binary_is_refused(scratch):
    sim = sim_with_exe(scratch, scratch / "no_such_binary")
    with pytest.raises(SolverError) as caught:
        nwt.run(sim)
    assert caught.value.code == "E403"


def test_an_abnormal_end_is_refused(scratch):
    sim = sim_with_exe(scratch, Path("/bin/false"))  # exits without a normal termination
    with pytest.raises(SolverError) as caught:
        nwt.run(sim)
    assert caught.value.code == "E401"


def observed_sim(scratch):
    """A built Sim with the heads and stamps of a finished run, and no budget file."""
    sim = nwt.build(small_model(), nwt.Options(), Call.local(scratch))
    sim.native["heads"] = np.zeros((1, 1, 9))
    sim.native["stamps"] = [(0, 0)]
    return sim


def test_a_drain_discharge_without_a_drain_term_is_refused(scratch):
    sim = observed_sim(scratch)
    with pytest.raises(SolverError) as caught:
        nwt.observe(sim, [Request(id="q", name="discharge", support="domain")])
    assert caught.value.code == "E406"


def test_a_stage_observation_is_refused(scratch):
    sim = observed_sim(scratch)
    with pytest.raises(SolverError) as caught:
        nwt.observe(sim, [Request(id="s", name="stage", support="lake", key="l1")])
    assert caught.value.code == "E407"
