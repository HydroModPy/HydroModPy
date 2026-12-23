"""The MODFLOW-NWT solver on the regular Dupuit strip: laws, end to end.

The strip is the validation case `dupuit_fixed_head_1d` (400 x 50 m, K = 1e-4 m/s, held
heads 10 m west and 5 m east). One test solves it with NWT and with MODFLOW 6 and checks the
two agree within 1 cm; one checks the steady budget of the NWT run closes; one runs the whole
pipeline on a small NWT project. The validation grid compares the heads to the exact profile.
"""

from __future__ import annotations

import dataclasses

import numpy as np
import pytest

from hydromodpy.call import Call
from hydromodpy.config.load import load
from hydromodpy.model.initial import SteadyStart
from hydromodpy.pipeline.run import run
from hydromodpy.platform import bin_dir, binary_name
from hydromodpy.solvers import Request, solve
from hydromodpy.solvers.modflow6 import flow as mf6
from hydromodpy.solvers.modflow_nwt import flow as nwt
from hydromodpy.store import MemoryStore
from tests.unit.test_mf6_build import fixed_head, small_model, time_axis
from validation_cases.cases import dupuit_fixed_head_1d
from validation_cases.grid import CLOSURE

H_M = 10.0  # the reference cell size of the case, m


def solver_binary(stem: str):
    return bin_dir() / binary_name(stem)


def dupuit_model():
    return dupuit_fixed_head_1d.build(H_M, "regular")


def nwt_options() -> nwt.Options:
    return nwt.Options(**CLOSURE["modflow_nwt"])


def mf6_options() -> mf6.Options:
    return mf6.Options(
        complexity="moderate",
        outer_dvclose=1e-8,
        inner_dvclose=1e-9,
        inner_rclose=1e-9,
        outer_maximum=500,
        inner_maximum=500,
    )


def final_head(sim) -> np.ndarray:
    """The last saved head of layer 0, (n,), in m."""
    heads = np.asarray(sim.native["heads"], dtype=float)
    return heads[-1][0] if heads.ndim == 3 else heads[0]


@pytest.mark.skipif(not solver_binary("mfnwt").is_file(), reason="mfnwt binary is missing")
@pytest.mark.skipif(not solver_binary("mf6").is_file(), reason="mf6 binary is missing")
def test_nwt_and_modflow6_agree_within_one_centimetre_on_the_dupuit_strip(scratch):
    model = dupuit_model()
    sim_nwt = solve(model, "modflow_nwt", nwt_options(), Call.local(scratch / "nwt"))
    sim_mf6 = solve(model, "modflow6", mf6_options(), Call.local(scratch / "mf6"))
    gap = float(np.max(np.abs(final_head(sim_nwt) - final_head(sim_mf6))))
    assert gap <= 0.01, f"NWT and MODFLOW 6 differ by {gap:.4f} m on the Dupuit strip"


@pytest.mark.skipif(not solver_binary("mfnwt").is_file(), reason="mfnwt binary is missing")
def test_the_steady_nwt_budget_closes(scratch):
    model = dupuit_model()
    sim = solve(model, "modflow_nwt", nwt_options(), Call.local(scratch / "nwt"))
    nlay, n = np.asarray(model.column.botm).shape
    cbc = sim.folder / f"{sim.native['sim_name']}.cbc"
    terms, order = nwt.budget(cbc, sim.native["stamps"], nlay, n)
    assert terms, "the run wrote no budget"
    for stamp in range(next(iter(terms.values())).shape[0]):
        net = sum(terms[term][stamp].sum() for term in order)
        gross = sum(abs(terms[term][stamp]).sum() for term in order)
        assert abs(net) <= 1e-3 * gross, f"stamp {stamp}: net {net:.3e} m3/s over gross {gross:.3e}"


def small_steady_start_model():
    """A 3x3 one-layer Model, transient over 1 day then 3 days, started by a steady solve."""
    from hydromodpy.grid import Grid
    from hydromodpy.model import Model
    from hydromodpy.model.boundaries import FixedHead
    from hydromodpy.model.column import Column
    from hydromodpy.model.initial import SteadyStart
    from hydromodpy.time import TimeAxis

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
    grid = Grid(
        vertices=vertices,
        cells=cells,
        centres=vertices[cells].mean(axis=1),
        engine="regular",
        shape=(3, 3),
        crs="EPSG:2154",
    )
    n = grid.n_cells
    t0 = np.datetime64("2003-01-01T00:00:00", "s")
    return Model(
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
            ends=np.array(
                [t0 + np.timedelta64(1, "D"), t0 + np.timedelta64(4, "D")], dtype="datetime64[s]"
            ),
            steady=np.array([False, False]),
            nstp=np.ones(2, dtype=np.int64),
            tsmult=np.ones(2),
        ),
        recharge=np.array([np.full(n, 1.0e-8), np.full(n, 5.0e-8)]),  # 1 d then 3 d, m/s
        initial=SteadyStart(),
        boundaries=(
            FixedHead(  # a held west side, so the steady start has a solution
                name="west",
                where="west",
                layers=np.array([0, 0, 0], dtype=np.int64),
                cells=np.array([0, 3, 6], dtype=np.int64),
                head=np.full((2, 3), 9.0),
                static=True,
            ),
        ),
    )


@pytest.mark.skipif(not solver_binary("mfnwt").is_file(), reason="mfnwt binary is missing")
def test_the_steady_start_is_forced_by_the_duration_weighted_mean(scratch):
    """1 day at 1e-8 m/s and 3 days at 5e-8 m/s give 4e-8 m/s in the steady start."""
    import flopy

    model = small_steady_start_model()
    sim = solve(model, "modflow_nwt", nwt_options(), Call.local(scratch / "nwt"))
    aux = sim.folder / "_steady_state_initialization" / f"{sim.native['sim_name']}_steady_ic"
    steady = flopy.modflow.Modflow.load(
        f"{aux.name}.nam",
        model_ws=str(aux),
        version="mfnwt",
        load_only=["RCH"],
        check=False,
        verbose=False,
    )
    recharge = np.asarray(steady.rch.rech.array[0], dtype=float).reshape(3, 3)
    np.testing.assert_allclose(recharge, np.full((3, 3), 4.0e-8), rtol=1e-6)


NWT_PROJECT = """
[run]
name = "dupuit_nwt_law"
precision = "exact"

[site.synthetic]
size = [400.0, 50.0]
cells = [40, 5]
corner = [0.0, 0.0]
shape = "flat"
base_elevation = 20.0

[model]
thickness = 20.0
K = 0.0001
initial = { head = "7.5 m" }

[model.boundaries]
west = 10.0
east = 5.0

[solver]
name = "modflow_nwt"
headtol = 1e-7
fluxtol = 1e-9
"""


@pytest.mark.skipif(not solver_binary("mfnwt").is_file(), reason="mfnwt binary is missing")
def test_the_whole_chain_runs_end_to_end_on_an_nwt_project(scratch):
    project = scratch / "project.toml"
    project.write_text(NWT_PROJECT)
    done = run(load(project))
    heads = done.field("head").values
    assert heads.shape[0] == 1  # one steady period
    assert np.isfinite(heads).all()
    # the run folder is sealed and holds the head field
    assert (done.path / "outcome.json").is_file()
    assert (done.path / "fields.zarr").is_dir()


def drying_model(**changes):
    """Three rows of five cells whose bottom falls to the east, held at 3 m there."""
    bottom = np.tile([9.0, 9.0, 5.0, 1.0, 0.0], 3)[None]
    model = small_model(nrow=3, ncol=5, recharge=1e-10, **changes)
    held = fixed_head([4, 9, 14], np.full((model.time.ends.size, 3), 3.0), "east_side", "east")
    column = dataclasses.replace(model.column, botm=bottom)
    return dataclasses.replace(model, column=column, boundaries=(held,))


@pytest.mark.skipif(not solver_binary("mfnwt").is_file(), reason="mfnwt binary is missing")
def test_a_dry_cell_is_missing_in_the_store_the_observations_and_each_step(scratch):
    seen = []
    sim = solve(
        drying_model(),
        "modflow_nwt",
        nwt.Options(),
        Call.local(scratch),
        on_step=lambda view: seen.append(view.head[0, 5]),
    )
    store = MemoryStore()
    nwt.read(sim, store)
    asked = [Request(id="dry", name="head", support="cell", cell=(0, 1, 0))]
    assert np.isnan(store.fields["head"][-1, 0, 5])
    assert np.isnan(nwt.observe(sim, asked)["dry"]).all()
    assert np.isnan(seen).all()


@pytest.mark.skipif(not solver_binary("mfnwt").is_file(), reason="mfnwt binary is missing")
def test_a_cell_dry_at_the_steady_start_begins_at_its_bottom(scratch):
    model = drying_model(time=time_axis((500.0, 5.0)), initial=SteadyStart())
    sim = solve(model, "modflow_nwt", nwt.Options(), Call.local(scratch))
    start = sim.native["flopy"].bas6.strt.array.reshape(1, 15)
    assert start[0, 6] == 9.0
    store = MemoryStore()
    nwt.read(sim, store)
    assert store.tables["mass_balance"]["percent_error"].abs().max() < 0.2
