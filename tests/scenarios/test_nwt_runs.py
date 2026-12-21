"""The MODFLOW-NWT solver on the regular Dupuit strip: laws, end to end.

The strip is the analytical case `dupuit_fixed_head_1d` (400 x 50 m, K = 1e-4 m/s, held
heads 10 m west and 5 m east): the exact Dupuit profile is
h(x) = sqrt(hw^2 + (he^2 - hw^2) (x - xw) / (xe - xw)). One test solves it with NWT and
with MODFLOW 6 and checks the two agree within 1 cm; one checks the steady budget of
the NWT run closes; one runs the whole pipeline on a small NWT project.
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "validation"))

from cases.dupuit_fixed_head_1d import CASE, exact  # noqa: E402
from flow_helpers import solver_binary  # noqa: E402
from grid import MF6_RUNTIME, NWT_TOLERANCES  # noqa: E402

from hydromodpy.call import Call  # noqa: E402
from hydromodpy.solvers import mf6, nwt, solve  # noqa: E402

H_M = 10.0  # the reference cell size of the case, m


def dupuit_model():
    return CASE.build(H_M, "regular")


def nwt_options() -> nwt.Options:
    return nwt.Options(name="law", runtime=nwt.Runtime(nwt=nwt.NwtOptions(**NWT_TOLERANCES)))


def mf6_options() -> mf6.Options:
    return mf6.Options(name="law", runtime=mf6.Runtime(**MF6_RUNTIME))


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


@pytest.mark.skipif(not solver_binary("mfnwt").is_file(), reason="mfnwt binary is missing")
def test_the_nwt_heads_match_the_dupuit_closed_form(scratch):
    from flow_helpers import boundary_sides

    model = dupuit_model()
    sim = solve(model, "modflow_nwt", nwt_options(), Call.local(scratch / "nwt"))
    grid = model.grid
    centres = np.asarray(grid.centres, dtype=float)
    sides = boundary_sides(grid)
    # the heads are posed at the centres of the held boundary cells
    west_x = float(np.mean(centres[sides["west"], 0]))
    east_x = float(np.mean(centres[sides["east"], 0]))
    reference = exact(centres[:, 0], np.array([0.0]), west_x, east_x)[0]
    max_error = float(np.max(np.abs(final_head(sim) - reference)))
    assert max_error <= 0.016, f"max error against the closed form {max_error:.4f} m"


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


NWT_PROJECT = """export = []

[workflow]
mode = "simulation"

[geographic]
source_mode = "synthetic"

[geographic.synthetic]
case_id = "validation_linear_head"

[geographic.synthetic.grid]
length_x = 400.0
length_y = 50.0
nx = 40
ny = 5

[geographic.synthetic.topography]
kind = "flat"
base_elevation = 20.0

[domain.depth_model]
kind = "constant_thickness"
thickness = 20.0

[domain.layers]
nlay = 1

[data]
types = []

[flow]
flow_regime = "steady"
param_list = ["K"]

[flow.param.K.field]
id = "K"
kind = "homogeneous"
unit = "m/s"
value = 0.0001

[flow.bc.west_side]
enabled = true
id = "west_side"
value = 10.0
units = "m"
kind = "dirichlet"
application_domain = "west side"

[flow.bc.east_side]
enabled = true
id = "east_side"
value = 5.0
units = "m"
kind = "dirichlet"
application_domain = "east side"

[flow.ic.h]
value = "7.5 m"
units = "m"
kind = "custom"

[flow.sinks_sources]

[transport]

[simulation]
name = "dupuit_nwt_law"

[[simulation.process]]
id = "flow_law"
kind = "flow"
solvers = ["modflow_nwt"]

[simulation.results]
keep_solver_files = false

[simulation.results.persistence]
field_precision = "exact"

[solver.modflow_nwt.runtime.nwt]
headtol = 1e-7
fluxtol = 1e-9

[display]
enabled = false

[observation]
"""


@pytest.mark.skipif(not solver_binary("mfnwt").is_file(), reason="mfnwt binary is missing")
def test_the_whole_chain_runs_end_to_end_on_an_nwt_project(scratch):
    from hydromodpy.pipeline.run import run_file

    project = scratch / "project.toml"
    project.write_text(NWT_PROJECT)
    result = run_file(project)
    heads = np.asarray(result.sim.native["heads"], dtype=float)
    assert heads.shape[0] == 1  # one steady period
    assert np.isfinite(heads).all()
    # the run folder is sealed and holds the head field
    assert (result.folder / "outcome.json").is_file()
    assert (result.folder / "fields.zarr").is_dir()
