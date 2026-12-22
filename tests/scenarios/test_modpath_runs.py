"""MODPATH 6 behind MODFLOW-NWT on small strips: the laws, end to end.

The strips are one layer, 3 x 10 cells of 10 m, confined (the held heads stand above the
top, so the saturated thickness H = 10 m is constant). The laws checked are the pore
velocity v = K i / n of a uniform flow, the return of a particle to its start when a
forward run is followed by a backward one, and the residence time of a 1D aquifer with a
uniform recharge, t = n H / R ln(x_stop / x0), where the water divide is at the no-flow
west edge, the fixed head holds the east cell and the particle stops at the west face of
that cell. One test runs a small TOML project through `pipeline.run.run_file`.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from hydromodpy.call import Call
from hydromodpy.grid import Grid
from hydromodpy.model import Model
from hydromodpy.model.boundaries import Drain, FixedHead
from hydromodpy.model.column import Column
from hydromodpy.model.initial import HeadRule
from hydromodpy.solvers import modpath, nwt, read, solve
from hydromodpy.store import MemoryStore
from hydromodpy.time import TimeAxis
from tests.unit.test_mf6_build import small_model, time_axis

K_M_S = 1e-4
POROSITY = 0.2
THICKNESS_M = 10.0
DX_M = 10.0
NROW, NCOL = 3, 10
X0, Y0 = 1000.0, 2000.0


def strip(
    seconds: float,
    recharge_m_s: float | None = None,
    west_head: float | None = 12.0,
    east_head: float = 11.0,
    steady: bool = False,
) -> Model:
    """A confined strip: top 10 m, bottom 0 m, K = 1e-4 m/s, held heads above the top."""
    xs = [X0 + i * DX_M for i in range(NCOL + 1)]
    ys = [Y0 + j * DX_M for j in range(NROW + 1)]
    vertices = np.array([(x, y) for y in ys for x in xs], dtype=float)
    cells = np.array(
        [
            [
                r * (NCOL + 1) + c,
                r * (NCOL + 1) + c + 1,
                (r + 1) * (NCOL + 1) + c + 1,
                (r + 1) * (NCOL + 1) + c,
            ]
            for r in range(NROW)
            for c in range(NCOL)
        ],
        dtype=np.int64,
    )
    grid = Grid(
        vertices=vertices,
        cells=cells,
        centres=vertices[cells].mean(axis=1),
        engine="regular",
        shape=(NROW, NCOL),
        crs="EPSG:2154",
    )
    n = grid.n_cells
    t0 = np.datetime64("2003-01-01T00:00:00", "s")
    boundaries = []
    if west_head is not None:
        boundaries.append(
            FixedHead(
                name="west",
                where="west",
                layers=np.zeros(NROW, dtype=np.int64),
                cells=np.array([r * NCOL for r in range(NROW)]),
                head=np.full((1, NROW), west_head),
                static=True,
            )
        )
    boundaries.append(
        FixedHead(
            name="east",
            where="east",
            layers=np.zeros(NROW, dtype=np.int64),
            cells=np.array([r * NCOL + NCOL - 1 for r in range(NROW)]),
            head=np.full((1, NROW), east_head),
            static=True,
        )
    )
    return Model(
        grid=grid,
        column=Column(
            ground=np.full(n, THICKNESS_M),
            top=np.full(n, THICKNESS_M),
            botm=np.zeros((1, n)),
            idomain=np.ones((1, n), dtype=np.int32),
        ),
        ground=np.full(n, THICKNESS_M),
        K=np.full((1, n), K_M_S),
        K33=None,
        Sy=np.full((1, n), POROSITY),
        Ss=np.full((1, n), 1e-5),
        time=TimeAxis(
            start=t0,
            ends=np.array([t0 + np.timedelta64(int(seconds), "s")], dtype="datetime64[s]"),
            steady=np.array([steady]),
            nstp=np.ones(1, dtype=np.int64),
            tsmult=np.ones(1),
        ),
        recharge=None if recharge_m_s is None else np.array([np.full(n, recharge_m_s)]),
        initial=HeadRule(kind="top"),
        boundaries=tuple(boundaries),
    )


def play(model: Model, scratch: Path, name: str, options: modpath.Options | None = None):
    """Solve the flow with NWT, carry MODPATH on it, and read the tracks in memory."""
    call = Call.local(scratch)
    flow = solve(model, "modflow_nwt", nwt.Options(name=name), call)
    sim = solve(
        model, "modpath", options or modpath.Options(porosity=POROSITY), call, upstream=(flow,)
    )
    store = MemoryStore()
    read(sim, store)
    return sim, store


def particle_of(store: MemoryStore, row: int, col: int) -> int:
    """The index of the particle released in the cell (row, col), from its start position."""
    x = store.fields["particle_x"][:, 0]
    y = store.fields["particle_y"][:, 0]
    want_x = X0 + (col + 0.5) * DX_M
    want_y = Y0 + (NROW - row - 0.5) * DX_M  # row 0 is the north, the highest y
    hits = np.nonzero((np.isclose(x, want_x)) & (np.isclose(y, want_y)))[0]
    assert hits.size == 1
    return int(hits[0])


def test_uniform_flow_moves_a_particle_at_K_i_over_n(scratch):
    """The held heads 12 m west and 11 m east over the 90 m between the held cells give
    i = 1/90, so v = K i / n and the displacement over T is v T."""
    seconds = 1_800_000.0
    model = strip(seconds)
    sim, store = play(model, scratch / "law", "uniform")
    p = particle_of(store, 0, 2)
    gradient = 1.0 / ((NCOL - 1) * DX_M)
    expected = K_M_S * gradient / POROSITY * seconds
    got = store.fields["particle_endpoint_x"][p] - store.fields["particle_x"][p, 0]
    assert abs(got - expected) <= 1e-3 * expected + 0.01


def test_forward_then_backward_brings_a_particle_back_to_its_start(scratch):
    """The forward run moves the particle exactly one cell east (v T = dx), so the backward
    run released in that cell at the end of the run returns to its start, to a centimetre."""
    seconds = 1_800_000.0
    model = strip(seconds)
    _, forward = play(model, scratch / "fw", "forward")
    p = particle_of(forward, 0, 2)
    end_x = forward.fields["particle_endpoint_x"][p]
    assert abs(end_x - (X0 + (2 + 1 + 0.5) * DX_M)) < 0.01  # it ended one cell east
    col = int((end_x - X0) // DX_M)
    import rasterio
    from rasterio.transform import from_origin

    values = np.zeros((NROW, NCOL), dtype=np.float32)
    values[0, col] = 1.0
    raster = scratch / "fw" / "end_cell.tif"
    with rasterio.open(
        raster,
        "w",
        driver="GTiff",
        height=NROW,
        width=NCOL,
        count=1,
        dtype="float32",
        transform=from_origin(X0, Y0 + NROW * DX_M, DX_M, DX_M),
        crs="EPSG:2154",
    ) as dst:
        dst.write(values, 1)
    options = modpath.Options(porosity=POROSITY, track_dir="backward", zone_partic=str(raster))
    _, backward = play(model, scratch / "bw", "backward", options)
    start_x = forward.fields["particle_x"][p, 0]
    assert abs(backward.fields["particle_endpoint_x"][0] - start_x) <= 0.01


def test_residence_time_in_a_1d_aquifer_with_uniform_recharge(scratch):
    """East fixed head only, no-flow west edge, uniform recharge R: q(x) = R x, so a
    particle released at x0 stops at the west face of the held cell, x_stop = 90 m, after
    t = n H / R ln(x_stop / x0). Confined and steady, so H is constant; the tolerance is
    the one of the mesh (measured 3e-4 on this 10 m grid)."""
    recharge = 1e-8  # m/s
    model = strip(86400.0, recharge_m_s=recharge, west_head=None, steady=True)
    _, store = play(model, scratch / "res", "residence")
    p = particle_of(store, 0, 2)
    x0 = store.fields["particle_x"][p, 0] - X0
    x_stop = (NCOL - 1) * DX_M
    expected_days = POROSITY * THICKNESS_M / recharge * np.log(x_stop / x0) / 86400.0
    got_days = store.fields["particle_endpoint_time"][p]
    assert store.fields["particle_endpoint_x"][p] == pytest.approx(X0 + x_stop, abs=0.01)
    assert abs(got_days - expected_days) <= 5e-3 * expected_days


def test_the_tracks_are_in_the_crs_of_the_mesh(scratch):
    """MODPATH counts x and y from the lower-left corner of the grid, so the corner is
    added back: the start of the particle of row 0 is at the highest y of the mesh."""
    model = strip(3600.0)
    _, store = play(model, scratch / "crs", "crs")
    p = particle_of(store, 0, 2)
    assert store.fields["particle_x"][p, 0] == pytest.approx(X0 + 2.5 * DX_M, abs=1e-6)
    assert store.fields["particle_y"][p, 0] == pytest.approx(Y0 + (NROW - 0.5) * DX_M, abs=1e-6)
    p_south = particle_of(store, NROW - 1, 2)
    assert store.fields["particle_y"][p_south, 0] == pytest.approx(Y0 + 0.5 * DX_M, abs=1e-6)


def test_each_release_zone(scratch):
    """'domain' releases one particle in every active cell (the held east column is not
    active), a raster releases only in the cells it marks."""
    model = strip(3600.0)
    _, store = play(model, scratch / "zones", "domain")
    # the two held columns are constant-head, not active cells
    assert store.fields["particle_x"].shape[0] == NROW * (NCOL - 2)
    import rasterio
    from rasterio.transform import from_origin

    values = np.zeros((NROW, NCOL), dtype=np.float32)
    values[1, 4] = 1.0
    raster = scratch / "zones" / "one.tif"
    with rasterio.open(
        raster,
        "w",
        driver="GTiff",
        height=NROW,
        width=NCOL,
        count=1,
        dtype="float32",
        transform=from_origin(X0, Y0 + NROW * DX_M, DX_M, DX_M),
        crs="EPSG:2154",
    ) as dst:
        dst.write(values, 1)
    options = modpath.Options(porosity=POROSITY, zone_partic=str(raster))
    _, one = play(model, scratch / "zones2", "raster", options)
    assert one.fields["particle_x"].shape[0] == 1
    p = particle_of(one, 1, 4)
    assert one.fields["particle_x"][p, 0] == pytest.approx(X0 + 4.5 * DX_M, abs=1e-6)


def test_a_seepage_drain_in_two_layers_stops_the_water_and_gives_it_back(scratch):
    """Forward, every particle ends in the draining cell. Backward from the seepage, it goes
    up to the recharge area: no zone holds it in the cell it starts from."""
    n = NCOL
    drain = Drain(
        layers=np.array([0]),
        cells=np.array([0]),
        elevation=np.array([8.0]),
        conductance=np.array([1.0e-2]),
    )
    model = small_model(
        ncol=n, nlay=2, time=time_axis((1.0,), steady=True), recharge=1e-8, boundaries=(drain,)
    )
    _, forward = play(model, scratch, "down", modpath.Options(porosity=POROSITY))
    x_end = np.asarray(forward.fields["particle_endpoint_x"])
    assert x_end.size == n
    assert (x_end <= DX_M).all()
    back = modpath.Options(porosity=POROSITY, zone_partic="seepage_clip", track_dir="backward")
    _, backward = play(model, scratch, "up", back)
    assert np.asarray(backward.fields["particle_x"]).shape[0] == 1  # one seepage cell
    assert float(np.asarray(backward.fields["particle_endpoint_x"])[0]) > DX_M


def test_sel_random_repeats_a_run(scratch):
    """The draw uses a fixed seed, so two runs release and track the same particles."""
    model = strip(3600.0)
    options = modpath.Options(porosity=POROSITY, sel_random=5)
    _, first = play(model, scratch / "a", "draw_a", options)
    _, second = play(model, scratch / "b", "draw_b", options)
    assert first.fields["particle_x"].shape[0] == 5
    for name in ("particle_x", "particle_y", "particle_z", "particle_time"):
        np.testing.assert_array_equal(first.fields[name], second.fields[name])


PROJECT = """export = []

[workflow]
mode = "simulation"

[geographic]
source_mode = "synthetic"

[geographic.synthetic]
case_id = "validation_linear_head"

[geographic.synthetic.grid]
length_x = 200.0
length_y = 50.0
nx = 20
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
value = 20.0
units = "m"
kind = "dirichlet"
application_domain = "west side"

[flow.bc.east_side]
enabled = true
id = "east_side"
value = 15.0
units = "m"
kind = "dirichlet"
application_domain = "east side"

[flow.ic.h]
value = "17.5 m"
units = "m"
kind = "custom"

[flow.sinks_sources]

[transport.modpath]
porosity = 0.2

[simulation]
name = "strip_modpath"

[[simulation.process]]
id = "flow_main"
kind = "flow"
solvers = ["modflow_nwt"]

[[simulation.process]]
id = "transport_main"
kind = "transport"
solvers = ["modpath"]

[simulation.results]
keep_solver_files = true

[simulation.results.persistence]
field_precision = "exact"

[solver.modflow_nwt.runtime.nwt]
headtol = 1e-7
fluxtol = 1e-9

[display]
enabled = false

[observation]
"""


def test_a_small_toml_project_runs_the_transport_end_to_end(scratch):
    from hydromodpy.pipeline.run import run_file

    project = scratch / "project.toml"
    project.write_text(PROJECT)
    result = run_file(project)
    assert len(result.transports) == 1
    store = MemoryStore()
    read(result.transports[0], store)
    n_particles = store.fields["particle_x"].shape[0]
    # one particle per active cell: the two held columns are constant-head, not active
    assert n_particles == 5 * (20 - 2)
    # the run folder keeps the MODPATH log in the work folder of the transport, not beside it
    transport_folder = result.transports[0].folder
    assert (transport_folder / "MPATH6.LOG").is_file()
    assert not (scratch / "MPATH6.LOG").exists()
    # every particle moved east, with the flow
    moved = store.fields["particle_endpoint_x"] - store.fields["particle_x"][:, 0]
    assert np.all(moved > 0.0)


def test_a_backward_particle_rises_to_the_water_table_where_its_water_entered(scratch):
    """Under a uniform recharge R, x = x_e exp(R t / (n H)) and z = H x_e / x along a path.

    So a particle at mid-height of the aquifer entered at half its distance to the divide, a
    time n H / R ln 2 before, wherever it is.
    """
    recharge = 1.0e-8
    age_d = POROSITY * THICKNESS_M / recharge * np.log(2.0) / 86400.0
    model = strip(4.0 * age_d * 86400.0, recharge_m_s=recharge, west_head=None, steady=True)
    options = modpath.Options(track_dir="backward", porosity=POROSITY)
    _, store = play(model, scratch, "age", options)
    x0 = store.fields["particle_x"][:, 0] - X0
    inside = x0 > DX_M  # the velocity of the cell on the divide is not linear from zero
    np.testing.assert_allclose(store.fields["particle_z"][:, 0], 0.5 * THICKNESS_M, atol=1e-3)
    np.testing.assert_allclose(store.fields["particle_endpoint_z"], THICKNESS_M, atol=1e-3)
    entered = store.fields["particle_endpoint_x"][inside] - X0
    np.testing.assert_allclose(entered, 0.5 * x0[inside], rtol=1e-3)
    np.testing.assert_allclose(store.fields["particle_endpoint_time"][inside], age_d, rtol=1e-3)


def test_the_stop_zone_reads_the_drain_and_the_recharge_of_the_whole_run(scratch):
    """The drain takes the water of the second period only, when it rains more."""
    n = NROW * NCOL
    days = (10.0, 30.0)
    model = small_model(
        nrow=NROW,
        ncol=NCOL,
        time=time_axis(days, steady=True),
        recharge=np.vstack([np.full(n, 1.0e-9), np.full(n, 4.0e-8)]),
        boundaries=(Drain(np.zeros(1, int), np.array([5]), np.array([6.0]), np.array([1.0e-2])),),
        initial=HeadRule("custom", 6.0),
    )
    flow = solve(model, "modflow_nwt", nwt.Options(name="mean"), Call.local(scratch))
    cbc = next(flow.folder.glob("*.cbc"))
    drained, recharge = modpath.drain_and_recharge(cbc, 1, n)
    mean = (10.0 * 1.0e-9 + 30.0 * 4.0e-8) / 40.0 * 100.0  # m3/s in a cell of 100 m2
    np.testing.assert_allclose(recharge, mean, rtol=1e-5)
    # steady, so all of it drains; the little rain of the first period is under the closure of NWT
    np.testing.assert_allclose(drained.sum(), mean * n, rtol=2e-2)
