"""Refusals of the MODFLOW-NWT solver: the 10 traits it ignores, and its own build refusals.

The trait rows play `rules.refuse_the_traits_the_solver_ignores` with sections that ask for
one trait each; the rule refuses them with E407 and the v2 sentence. The build rows refuse
what the NWT adapter refuses in the v2: a pass-through cell, a missing K, a Kv with a vka
ratio, a non-regular mesh, a constant head below the bottom.
"""

from __future__ import annotations

import dataclasses
from types import SimpleNamespace as NS

import numpy as np
import pytest

from hydromodpy.call import Call
from hydromodpy.errors import ConfigError, SolverError
from hydromodpy.solvers import nwt, rules, solver_section
from hydromodpy.solvers.rules import refuse_the_traits_the_solver_ignores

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
    "stream",
)


def base_flow() -> NS:
    """A [flow] section that asks for no trait."""
    return NS(
        bc={},
        ic={},
        restart_from=None,
        param={},
        model_fields_set=set(),
        sinks_sources=NS(
            lakes={},
            sfr={},
            flow_barriers={},
            wells={},
            recharge=NS(soil=None, enabled=False, etp=None),
        ),
    )


def base_domain() -> NS:
    return NS(
        layers=NS(genmtd_lay="flat", pinch_out="keep_min_thickness", layer_count=1),
        model_fields_set=set(),
    )


def sections_with(trait: str) -> tuple[NS, NS]:
    """The flow and domain sections that ask for exactly one refused trait."""
    flow, domain = base_flow(), base_domain()
    if trait == "cutoff_wall":
        flow.sinks_sources.lakes = {"l1": NS(enabled=True, cutoff_wall=2.0)}
    elif trait == "cyclic_start":
        flow.ic = {"ic": NS(kind="spinup_cyclic")}
    elif trait == "flow_barriers":
        flow.sinks_sources.flow_barriers = {"b1": NS(enabled=True)}
    elif trait == "k_tensor":
        flow.param = {"K22": NS()}
    elif trait == "lake":
        flow.sinks_sources.lakes = {"l1": NS(enabled=True, cutoff_wall=None)}
    elif trait == "pass_through":
        domain.layers = NS(genmtd_lay="surfaces", pinch_out="pass_through", layer_count=2)
    elif trait == "prior_state":
        flow.restart_from = NS()
    elif trait == "sfr":
        flow.sinks_sources.sfr = {"s1": NS(enabled=True)}
    elif trait == "soil":
        flow.sinks_sources.recharge.soil = NS()
    elif trait == "stream":
        flow.bc = {"stream": NS(enabled=True)}
    else:
        raise AssertionError(trait)
    return flow, domain


@pytest.mark.parametrize("trait", REFUSED_TRAITS)
def test_a_trait_the_nwt_ignores_is_refused_with_the_v2_sentence(trait: str):
    flow, domain = sections_with(trait)
    simulation = NS(process=[NS(solvers=["modflow_nwt"])])
    solver = solver_section()()  # backend None, the process names the solver
    with pytest.raises(SolverError) as caught:
        refuse_the_traits_the_solver_ignores(simulation, solver, flow, domain)
    assert caught.value.code == "E407"
    message = str(caught.value)
    assert "solver.backend = 'modflow_nwt' does not honor" in message
    assert f"({trait})" in message


# -- the own refusals of the build -----------------------------------------------------------


def grid_3x3():
    from hydromodpy.grid import Grid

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


def small_model(scratch, **kwargs):
    from hydromodpy.model import Model
    from hydromodpy.model.column import Column
    from hydromodpy.model.initial import HeadRule
    from hydromodpy.time import TimeAxis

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


def test_a_non_regular_mesh_is_refused(scratch):
    grid = grid_3x3()
    other = dataclasses.replace(grid, engine="voronoi", shape=None)
    with pytest.raises(SolverError) as caught:
        nwt.build(small_model(scratch, grid=other), nwt.Options(name="t"), Call.local(scratch))
    assert caught.value.code == "E407"
    assert "regular raster" in str(caught.value)


def test_a_pass_through_cell_is_refused(scratch):
    from hydromodpy.model.column import Column

    column = Column(
        ground=np.full(9, 10.0),
        top=np.full(9, 10.0),
        botm=np.full((1, 9), 5.0),
        idomain=np.where(np.arange(9) == 4, -1, 1).reshape(1, 9).astype(np.int32),
    )
    model = small_model(scratch, column=column)
    with pytest.raises(ConfigError) as caught:
        nwt.build(model, nwt.Options(name="t"), Call.local(scratch))
    assert caught.value.code == "E101"
    assert "pass-through" in str(caught.value)


def test_a_missing_k_is_refused(scratch):
    with pytest.raises(SolverError) as caught:
        nwt.build(small_model(scratch, K=None), nwt.Options(name="t"), Call.local(scratch))
    assert caught.value.code == "E405"
    assert "modflow_nwt reads K on every cell" in str(caught.value)


def test_a_kv_with_a_vka_ratio_is_refused(scratch):
    model = small_model(scratch, K33=np.full((1, 9), 1e-6))
    opts = nwt.Options(name="t", process_specific=nwt.ProcessSpecific(vka=2.0))
    with pytest.raises(ConfigError) as caught:
        nwt.build(model, opts, Call.local(scratch))
    assert caught.value.code == "E101"
    assert "vka=2.0" in str(caught.value)


def test_a_constant_head_below_the_bottom_is_refused(scratch):
    from hydromodpy.model.boundaries import FixedHead

    side = FixedHead(
        name="west",
        where="west",
        layers=np.array([0, 0, 0], dtype=np.int64),
        cells=np.array([0, 3, 6], dtype=np.int64),
        head=np.full((1, 3), 1.0),
    )
    model = small_model(scratch, boundaries=(side,))
    with pytest.raises(SolverError) as caught:
        nwt.build(model, nwt.Options(name="t"), Call.local(scratch))
    assert caught.value.code == "E405"


def test_the_rule_module_is_the_one_the_config_checks():
    assert "refuse_the_traits_the_solver_ignores" in rules.RULES
