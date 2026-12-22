"""The MT3D-USGS transport behind MODFLOW-NWT: the laws its numbers must keep.

Every test builds a small one-layer Model, solves it with MODFLOW-NWT (the flow the
transport follows through its LMT link file) and runs the transport on it. The laws:
a recharge and an initial concentration equal to the same value keep the field uniform,
the solute mass balance closes, a decay alone follows exp(-lambda t) (first order) or
C0 - lambda t (zero order), a front in a 1D unconfined strip moves at q/n, every
advection scheme runs and TVD keeps the front sharper than upstream, a cell that NWT
dried is NaN in the store and its mass stays in the balance, and a run that stops at
MXSTRN is refused.
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "validation"))

from flow_helpers import (  # noqa: E402
    boundary_sides,
    box_grid,
    fixed_head_bc,
    one_layer_model,
    solver_binary,
    steady_time,
    stepped_time,
)

from hydromodpy.call import Call  # noqa: E402
from hydromodpy.errors import SolverError  # noqa: E402
from hydromodpy.model.boundaries import Drain  # noqa: E402
from hydromodpy.model.initial import HeadRule  # noqa: E402
from hydromodpy.model.wells import Well  # noqa: E402
from hydromodpy.solvers import (  # noqa: E402
    mt3dms,  # noqa: E402
    nwt,
    read,
    solve,
)
from hydromodpy.store import MemoryStore  # noqa: E402
from hydromodpy.time import lengths  # noqa: E402
from tests.unit.test_mf6_build import time_axis  # noqa: E402

needs_binaries = pytest.mark.skipif(
    not (solver_binary("mfnwt").is_file() and solver_binary("mt3dusgs").is_file()),
    reason="mfnwt or mt3dusgs binary is missing",
)

CELL_M = 10.0  # cell size of every strip below, m
POROSITY = 0.2  # -, the porosity given to the transport (not the Sy of the flow)


def strip_model(
    lx: float = 200.0,
    ly: float = 30.0,
    ground: float = 10.0,
    bottom: float = 0.0,
    k: float = 1.0e-4,
    sy: float = 0.1,
    recharge=None,
    time=None,
    boundaries=(),
    wells=(),
):
    """A one-layer strip Model in SI units, h = CELL_M."""
    grid = box_grid("regular", lx, ly, CELL_M)
    n = grid.n_cells
    if recharge is None:
        recharge = np.zeros((int(time.ends.size), n))
    if time is None:
        time = steady_time(10.0)
    model = one_layer_model(
        grid,
        ground=ground,
        bottom=bottom,
        K=k,
        Sy=sy,
        Ss=1.0e-5,
        recharge=np.asarray(recharge, dtype=float),
        time=time,
        initial=HeadRule("custom", 0.5 * (ground + bottom)),
        boundaries=tuple(boundaries),
    )
    if wells:
        model = type(model)(**{**model.__dict__, "wells": tuple(wells)})
    return model


def run_transport(scratch, model, **options):
    """Solve the flow with the link file on, run mt3dms on it, read into a MemoryStore.

    Returns (flow Sim, transport Sim, store).
    """
    flow = solve(
        model,
        "modflow_nwt",
        mt3dms.flow_options(nwt.Options()),
        Call.local(scratch / "flow"),
    )
    opts = mt3dms.Options(porosity=POROSITY, **options)
    sim = solve(model, "mt3dms", opts, Call.local(scratch / "mt"), upstream=(flow,), label="NO3")
    store = MemoryStore(precision="exact")
    read(flow, store)  # the flow writes the time axis
    read(sim, store)
    return flow, sim, store


def east_drain():
    """A drain at 5 m along the south row of the strip."""
    n = 20
    cells = np.arange(2 * n, 3 * n, dtype=np.int64)
    return (Drain(np.zeros(n, dtype=np.int64), cells, np.full(n, 5.0), np.full(n, 1.0e-2)),)


def concentration(store: MemoryStore) -> np.ndarray:
    """The stored concentration (time, nlay, n) of the solute."""
    return np.asarray(store.fields["concentration_no3"], dtype=float)


@pytest.mark.parametrize(
    ("value", "text"),
    [
        (13046400.0, "  13046400"),
        (1234578.24, "1234578.24"),
        (31622400.0, "  31622400"),
        (946684800.5, "946684800."),
        (1.0, "         1"),
    ],
)
def test_a_time_fills_the_ten_columns_of_its_format(value, text):
    written = mt3dms.ten_columns(value)
    assert len(written) == 10
    assert float(written) == pytest.approx(float(text), rel=1.0e-9)


@needs_binaries
@pytest.mark.parametrize(
    "days",
    [(31, 28, 31, 30, 31), (365, 366, 365), (14.2891, 14.2891), (1,) * 130],
    ids=["months", "leap_year", "not_whole_seconds", "days"],
)
def test_the_calendar_of_a_run_is_kept_whatever_its_digits(scratch, days):
    """One concentration per period, and the solute that entered is c R A over the whole run."""
    time = time_axis(days)
    rate = 1.0e-8  # m/s
    model = strip_model(recharge=np.full((len(days), 60), rate), time=time, boundaries=east_drain())
    _, _, store = run_transport(scratch, model, recharge_concentration=0.05)
    assert concentration(store).shape[0] == len(days)
    table = store.tables["mass_balance"]
    solute = table[table["quantity"] == "NO3"]
    seconds = lengths(time)
    entered = 0.05 * rate * 60 * CELL_M**2 * seconds
    np.testing.assert_allclose(
        (solute["total_in"] - solute["storage_in"]) * seconds, entered, rtol=1.0e-3
    )


@needs_binaries
def test_a_box_that_exchanges_nothing_has_no_percent_error(scratch):
    model = strip_model(time=time_axis((10.0,), nstp=4), recharge=np.zeros((1, 60)))
    _, _, store = run_transport(scratch, model, initial_concentration=1.0)
    table = store.tables["mass_balance"]
    assert (table.loc[table["quantity"] == "NO3", "percent_error"] == 0.0).all()


def test_flow_options_turns_the_link_file_on_and_nothing_else():
    base = nwt.Options()
    changed = mt3dms.flow_options(base)
    assert changed.link == "mt3d_link.ftl"
    assert changed.model_dump(exclude={"link"}) == base.model_dump(exclude={"link"})
    assert base.link is None  # the flow options given are not mutated


@needs_binaries
def test_a_uniform_concentration_equal_to_the_recharge_stays_uniform(scratch):
    """Recharge at C_s with an initial C_s: the field stays C_s everywhere."""
    c_s = 0.05  # kg/m3
    grid_n = 60
    model = strip_model(
        recharge=np.full((1, grid_n), 1.0e-8),
        time=steady_time(10.0),  # a steady flow period: no storage term moves the solute
        boundaries=(
            Drain(
                layers=np.zeros(grid_n // 3, dtype=np.int64),
                cells=np.arange(2 * 20, 3 * 20, dtype=np.int64),  # the east row drains
                elevation=np.full(grid_n // 3, 5.0),
                conductance=np.full(grid_n // 3, 1.0e-2),
            ),
        ),
    )
    flow, sim, store = run_transport(
        scratch, model, initial_concentration=c_s, recharge_concentration=c_s
    )
    conc = concentration(store)
    assert conc.shape == (1, 1, grid_n)
    active = np.asarray(model.column.idomain) > 0
    for k in range(conc.shape[0]):
        got = conc[k][0][active[0]]
        np.testing.assert_allclose(got, c_s, rtol=1.0e-4)


@needs_binaries
def test_the_solute_mass_balance_holds_the_mass_of_the_aquifer(scratch):
    """In minus out is zero, and the storage terms give the change of the mass in the pores."""
    west = Drain(
        layers=np.zeros(3, dtype=np.int64),
        cells=np.array([0, 20, 40]),
        elevation=np.full(3, 4.5),
        conductance=np.full(3, 1.0e-3),
    )
    model = strip_model(
        recharge=np.repeat([[2.0e-7], [1.0e-8]], 60, axis=1),
        time=stepped_time(10 * 86400.0, 2, nstp=10),
        boundaries=(west,),
        sy=POROSITY,  # the water the table frees is then all the water of the pores
    )
    _, _, store = run_transport(
        scratch, model, initial_concentration=0.02, recharge_concentration=[0.05, 0.1]
    )
    rows = store.tables["mass_balance"]
    rows = rows[rows["quantity"] == "NO3"]
    assert list(rows["timestep"]) == [0, 1]
    assert (rows["percent_error"].abs() <= 1.0e-3).all()
    head = np.asarray(store.fields["head"])[:, 0]
    pore_water = POROSITY * head * CELL_M**2  # m3, the bottom is at 0 m
    mass = np.sum(pore_water * concentration(store)[:, 0], axis=1)  # kg, end of each period
    taken = (rows["storage_out"] - rows["storage_in"]).to_numpy()[1] * 10 * 86400.0
    assert abs(taken - (mass[1] - mass[0])) < 1.0e-3 * mass[0]


@needs_binaries
@pytest.mark.parametrize(
    "order, rate, expected",
    [
        (1, 1.0e-7, lambda c0, t, r: c0 * np.exp(-r * t)),  # first order, 1/s
        (0, 1.0e-6, lambda c0, t, r: c0 - r * t),  # zero order, kg/m3/s
    ],
    ids=["first_order", "zero_order"],
)
def test_decay_alone_follows_the_closed_form(scratch, order, rate, expected):
    """No flow, no recharge: C(t) = C0 exp(-lambda t) or C0 - lambda t, in every cell.

    The period is cut into 10 steps so the implicit decay of the solver, applied per
    transport step, stays within 1e-3 of the closed form.
    """
    c0, days = 1.0, 10.0
    model = strip_model(time=stepped_time(days * 86400.0, 1, nstp=10))  # no recharge, no boundary
    unit = "kg/m3/s" if order == 0 else "1/s"
    flow, sim, store = run_transport(
        scratch, model, initial_concentration=c0, react_order=order, decay_rate=f"{rate} {unit}"
    )
    conc = concentration(store)
    want = expected(c0, days * 86400.0, rate)
    assert want > 0.0
    np.testing.assert_allclose(conc[-1][0], want, rtol=1.0e-3)


@needs_binaries
def test_a_front_in_a_1d_column_moves_at_q_over_n(scratch):
    """Unconfined 1D strip, held heads: the front of the flushed inlet moves at v = q/n."""
    lx, hw, he, k = 400.0, 10.0, 5.0, 1.0e-4
    days = 100.0
    model = strip_model(
        lx=lx,
        ly=CELL_M,
        ground=20.0,
        k=k,
        sy=POROSITY,
        time=steady_time(days),
        boundaries=(
            fixed_head_bc("west", "west", np.array([0]), hw),
            fixed_head_bc("east", "east", np.array([39]), he),
        ),
    )
    flow, sim, store = run_transport(scratch, model, initial_concentration=1.0)
    profile = concentration(store)[-1][0]  # one row, 40 cells
    # Dupuit: q = K (hw^2 - he^2) / (2 L) is the constant specific discharge, L between
    # the two held cell centres
    centres = np.asarray(model.grid.centres, dtype=float)
    length = float(centres[39, 0] - centres[0, 0])
    # Dupuit: h dh/dx = (he^2 - hw^2) / (2 L), so the inlet gradient is i = that / hw
    gradient = (hw**2 - he**2) / (2.0 * length * hw)
    q = k * gradient  # Darcy flux at the inlet, m/s
    front = q / POROSITY * days * 86400.0  # m from the west face of the domain
    above = np.flatnonzero(profile >= 0.5)
    first = int(above[0])
    frac = (0.5 - profile[first - 1]) / (profile[first] - profile[first - 1])
    measured = centres[first - 1, 0] + frac * CELL_M
    assert abs(measured - front) <= 1.5 * CELL_M, (
        f"front at {measured:.1f} m, q/n gives {front:.1f} m"
    )


@needs_binaries
@pytest.mark.parametrize("scheme", ["TVD", "upstream", "central"])
def test_every_scheme_runs(scratch, scheme):
    model = strip_model(
        lx=400.0,
        ly=CELL_M,
        ground=20.0,
        time=steady_time(100.0),
        boundaries=(
            fixed_head_bc("west", "west", np.array([0]), 10.0),
            fixed_head_bc("east", "east", np.array([39]), 5.0),
        ),
    )
    flow, sim, store = run_transport(scratch, model, initial_concentration=1.0, scheme=scheme)
    conc = concentration(store)
    assert conc.shape == (1, 1, 40)
    # central differencing oscillates a little around the front, so allow a small overshoot
    assert np.isfinite(conc).all() and (conc >= -0.05).all() and (conc <= 1.05).all()


@needs_binaries
def test_tvd_is_sharper_than_upstream(scratch):
    """The same front: fewer cells between 5 % and 95 % of the inlet value with TVD."""
    widths = {}
    for scheme in ("TVD", "upstream"):
        model = strip_model(
            lx=400.0,
            ly=CELL_M,
            ground=20.0,
            time=steady_time(100.0),
            boundaries=(
                fixed_head_bc("west", "west", np.array([0]), 10.0),
                fixed_head_bc("east", "east", np.array([39]), 5.0),
            ),
        )
        flow, sim, store = run_transport(
            scratch / scheme, model, initial_concentration=1.0, scheme=scheme
        )
        profile = concentration(store)[-1][0][1:]  # the forced inlet cell is left out
        widths[scheme] = int(np.sum((profile > 0.05) & (profile < 0.95)))
    assert widths["TVD"] < widths["upstream"], f"front widths {widths}"


@needs_binaries
def test_a_cell_dried_by_nwt_is_nan_and_keeps_its_mass(scratch):
    """A pump dries a cell: it reads CINACT in the UCN, NaN in the store, and the
    balance still closes, so the solute mass of the dried cell did not vanish."""
    well_cell = 31  # row 1, column 11 of the 3 x 20 strip
    model = strip_model(
        ground=1.0,
        k=1.0e-5,
        sy=0.1,
        time=stepped_time(30 * 86400.0, 2),
        boundaries=(
            fixed_head_bc("west", "west", np.array([0, 20, 40]), 1.0, nper=2),
            fixed_head_bc("east", "east", np.array([19, 39, 59]), 0.5, nper=2),
        ),
        wells=(Well("pump", 0, well_cell, np.array([-0.05, -0.05])),),
    )
    flow, sim, store = run_transport(scratch, model, initial_concentration=1.0)
    conc = concentration(store)
    assert np.isnan(conc[:, 0, well_cell]).all()  # the dried cell is NaN in the store
    assert np.isfinite(conc[:, 0, 0]).all()  # the rest of the domain is solved
    import flopy.utils.binaryfile as bf

    ucn = bf.UcnFile(str(next(sim.folder.glob("*.UCN"))))
    try:
        raw = np.asarray(ucn.get_data(totim=ucn.get_times()[-1]), dtype=float).reshape(-1)
        assert raw[well_cell] >= mt3dms.INACTIVE_CONCENTRATION / 2.0  # CINACT in the UCN
    finally:
        ucn.close()
    rows = store.tables["mass_balance"]
    rows = rows[rows["quantity"] == "NO3"]
    assert (rows["percent_error"].abs() <= 1.0e-3).all()  # the mass balance still closes


@needs_binaries
def test_a_run_that_stops_at_mxstrn_is_refused(scratch, monkeypatch):
    """MXSTRN = 1 stops the first period early: run refuses it instead of reading it."""
    monkeypatch.setattr(mt3dms, "MAX_TRANSPORT_STEPS", 1)
    model = strip_model(
        recharge=np.full((2, 60), 1.0e-8),
        time=stepped_time(10 * 86400.0, 2),
        boundaries=(
            fixed_head_bc("west", "west", np.array([0, 20, 40]), 9.0, nper=2),
            fixed_head_bc("east", "east", np.array([19, 39, 59]), 6.0, nper=2),
        ),
    )
    flow = solve(
        model,
        "modflow_nwt",
        mt3dms.flow_options(nwt.Options()),
        Call.local(scratch / "flow"),
    )
    sim = solve(
        model,
        "mt3dms",
        mt3dms.Options(porosity=POROSITY),
        Call.local(scratch / "mt"),
        upstream=(flow,),
        build_only=True,
        label="NO3",
    )
    with pytest.raises(SolverError, match="MXSTRN"):
        mt3dms.run(sim)


@needs_binaries
def test_read_refuses_a_transport_that_did_not_run(scratch):
    model = strip_model(
        time=steady_time(10.0),
        boundaries=(
            fixed_head_bc("west", "west", np.array([0, 20, 40]), 9.0),
            fixed_head_bc("east", "east", np.array([19, 39, 59]), 6.0),
        ),
    )
    flow = solve(
        model,
        "modflow_nwt",
        mt3dms.flow_options(nwt.Options()),
        Call.local(scratch / "flow"),
    )
    sim = solve(
        model,
        "mt3dms",
        mt3dms.Options(porosity=POROSITY),
        Call.local(scratch / "mt"),
        upstream=(flow,),
        build_only=True,
        label="NO3",
    )
    with pytest.raises(SolverError, match="did not run"):
        read(sim, MemoryStore())
