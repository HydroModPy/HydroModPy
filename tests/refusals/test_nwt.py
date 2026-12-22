"""Refusals of the MODFLOW-NWT solver, one input per row: error class and code.

The trait rows play `rules.refuse_the_traits_the_solver_ignores` with sections that ask
for one trait each. The build rows refuse what the NWT build refuses: a non-regular
mesh, a missing or NaN K, a pass-through cell, a Kv with a vka ratio, a constant head
below the bottom of its cell.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path
from types import SimpleNamespace as NS

import numpy as np
import pytest
from pydantic import ValidationError

from hydromodpy.call import Call
from hydromodpy.errors import ConfigError, SolverError
from hydromodpy.solvers import Request, mf6, nwt, rules, solver_section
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
def test_a_trait_the_nwt_ignores_is_refused(trait: str):
    flow, domain = sections_with(trait)
    simulation = NS(process=[NS(kind="flow", solvers=["modflow_nwt"])])
    solver = solver_section()()  # backend None, the process names the solver
    with pytest.raises(SolverError) as caught:
        refuse_the_traits_the_solver_ignores(simulation, solver, flow, domain)
    assert caught.value.code == "E407"
    assert f"({trait})" in str(caught.value)


def test_the_rule_module_is_the_one_the_config_checks():
    assert "refuse_the_traits_the_solver_ignores" in rules.RULES


# -- the own refusals of the build, one row each -------------------------------------------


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


@pytest.mark.parametrize(
    ("change", "opts", "error", "code"),
    [
        (
            lambda m: dataclasses.replace(
                m, grid=dataclasses.replace(m.grid, engine="voronoi", shape=None)
            ),
            nwt.Options(name="t"),
            SolverError,
            "E407",
        ),
        (lambda m: dataclasses.replace(m, K=None), nwt.Options(name="t"), SolverError, "E405"),
        (
            lambda m: dataclasses.replace(m, K=np.full_like(m.K, np.nan)),
            nwt.Options(name="t"),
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
            nwt.Options(name="t"),
            ConfigError,
            "E101",
        ),
        (
            lambda m: dataclasses.replace(m, K33=np.full((1, 9), 1e-6)),
            nwt.Options(name="t", process_specific=nwt.ProcessSpecific(vka=2.0)),
            ConfigError,
            "E101",
        ),
    ],
)
def test_a_build_input_the_nwt_refuses(change, opts, error, code, scratch):
    model = change(small_model(scratch))
    with pytest.raises(error) as caught:
        nwt.build(model, opts, Call.local(scratch))
    assert caught.value.code == code


def test_a_constant_head_below_the_bottom_is_refused(scratch):
    from hydromodpy.model.boundaries import FixedHead

    side = FixedHead(
        name="west",
        where="west",
        layers=np.array([0, 0, 0], dtype=np.int64),
        cells=np.array([0, 3, 6], dtype=np.int64),
        head=np.full((1, 3), 1.0),  # below the 5 m bottom of every cell
    )
    model = small_model(scratch, boundaries=(side,))
    with pytest.raises(SolverError) as caught:
        nwt.build(model, nwt.Options(name="t"), Call.local(scratch))
    assert caught.value.code == "E405"


@pytest.mark.parametrize(
    ("section", "key"),
    [(nwt.ProcessSpecific, "exdp"), (mf6.ProcessSpecific, "evt_extinction_depth")],
)
def test_the_extinction_depth_is_refused_in_a_solver_section(section, key):
    # a resolved configuration carries the default, so only another value is refused
    assert getattr(section(**{key: 1.0}), key) == 1.0
    with pytest.raises(ValidationError, match="flow.sinks_sources.etp. extinction_depth"):
        section(**{key: 2.0})


# -- the refusals of the run and of observe, one row each -----------------------------------


def sim_with_exe(scratch, exe: Path):
    """A built small-model Sim whose binary is `exe`, run without the real mfnwt."""
    sim = nwt.build(small_model(scratch), nwt.Options(name="t"), Call.local(scratch))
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
    sim = nwt.build(small_model(scratch), nwt.Options(name="t"), Call.local(scratch))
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


@pytest.mark.parametrize("solver", [mf6, nwt])
def test_an_unknown_key_of_top_sampling_is_refused(solver):
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        solver.Options(sgrid={"top_sampling": {"statistic": "min"}})


def test_a_zonal_top_with_channels_is_refused_on_nwt_alone():
    zonal = {"top_sampling": {"mode": "zonal"}}
    with pytest.raises(ValidationError, match="reads no channel"):
        nwt.Options(sgrid=zonal)
    assert mf6.Options(sgrid=zonal).sgrid.top_sampling.channel_source == "streams_raster"
    zonal["top_sampling"]["channel_source"] = "none"
    assert nwt.Options(sgrid=zonal).sgrid.top_sampling.mode == "zonal"
