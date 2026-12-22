"""Property laws for `hydromodpy/model/`: ETP, climate, estimates, streams, transfers, lake_bed.

Each law checks a physical, geometric or conservation invariant: hemispheric symmetry and
temperature monotonicity of ETP, area-weighted volume conservation and closure scaling in
climate, Eckhardt-Chapman equivalence and WTF datum invariance in estimates, crossing length
conservation and bed bounds in streams, path consistency of drainage transfers, and rank-
preserving abacus reconciliation and column regrade thickness floors in lake beds.
"""

from __future__ import annotations

import numpy as np
import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st
from shapely.geometry import LineString

from hydromodpy.grid import Grid
from hydromodpy.mesh.regular import quad_grid
from hydromodpy.model.climate import area_weights, closure_factor, on_cells, scenario
from hydromodpy.model.column import Column
from hydromodpy.model.estimates import (
    chapman_maxwell,
    eckhardt,
    guttman_zuckerman,
    recession_constant,
    turc,
    wtf,
)
from hydromodpy.model.etp import day_length_forsythe, extraterrestrial_radiation, hamon, oudin
from hydromodpy.model.lake_bed import (
    reconcile_bed_to_abacus,
    regrade_column_active_top,
    regrade_column_to_bed,
    simulate_abacus,
)
from hydromodpy.model.streams import (
    RTP_ABOVE_BOTTOM_M,
    bed_profile,
    crossing_pieces,
    forcing_targets,
    freeze_network,
    number_reaches,
    route_catchment_runoff,
)
from hydromodpy.model.transfers import drainage_transfers
from hydromodpy.terrain.routing import build_downhill_graph, cell_adjacency_from_face_connectivity


def _flt(lo: float, hi: float):
    return st.floats(lo, hi, allow_nan=False, allow_infinity=False)


def _regular_grid(nrow: int, ncol: int, dx: float, dy: float) -> Grid:
    v, c = quad_grid(nrow, ncol, dx, dy, 0.0, 0.0)
    return Grid(v, c, v[c].mean(axis=1), engine="regular", shape=(nrow, ncol))


@settings(max_examples=40, deadline=None)
@given(t_low=_flt(-25.0, 30.0), dt=_flt(0.1, 15.0), lat=_flt(-60.0, 60.0), day=st.integers(0, 364))
def test_etp_is_nonnegative_monotone_in_temperature_and_hemisphere_symmetric(t_low, dt, lat, day):
    days = np.array([np.datetime64("2021-01-01") + np.timedelta64(day, "D")])
    phi = np.array([lat, -lat, 0.0])
    re, dl = extraterrestrial_radiation(phi, days), day_length_forsythe(phi, days)
    assert np.all(re >= 0.0) and np.all((dl >= 0.0) & (dl <= 24.0))
    # Opposite latitudes have complementary day lengths summing to 24 h; equator is 12 h.
    assert dl[0, 0] + dl[0, 1] == pytest.approx(24.0, rel=1e-12, abs=1e-12)
    assert dl[0, 2] == pytest.approx(12.0, rel=1e-12, abs=1e-12)

    t1, t2 = np.full((1, 3), t_low), np.full((1, 3), t_low + dt)
    ou1, ou2 = oudin(t1, phi, days), oudin(t2, phi, days)
    ha1, ha2 = hamon(t1, phi, days), hamon(t2, phi, days)
    assert np.all(ou1 >= 0.0) and np.all(ha1 >= 0.0) and np.all(ou2 >= ou1) and np.all(ha2 > ha1)
    if t_low <= -5.0:
        assert np.all(ou1 == 0.0)
    else:
        t_double = np.full((1, 3), -5.0 + 2.0 * (t_low + 5.0))
        np.testing.assert_allclose(oudin(t_double, phi, days), 2.0 * ou1, rtol=1e-12, atol=1e-12)
    assert ha1[0, 0] + ha1[0, 1] == pytest.approx(2.0 * ha1[0, 2], rel=1e-12, abs=1e-12)


@settings(max_examples=30, deadline=None)
@given(
    nrow=st.integers(2, 4),
    ncol=st.integers(2, 4),
    ny=st.integers(2, 5),
    nx=st.integers(2, 5),
    y_desc=st.booleans(),
    scale=_flt(0.2, 5.0),
    const=_flt(0.0, 50.0),
    seed=st.integers(0, 10_000),
)
def test_climate_area_projection_conserves_volume_and_scenario_closure_scale(
    nrow, ncol, ny, nx, y_desc, scale, const, seed
):
    rng = np.random.default_rng(seed)
    grid = _regular_grid(nrow, ncol, 100.0 / ncol, 120.0 / nrow)
    dx_p, dy_p = 100.0 / nx, 120.0 / ny
    x = (np.arange(nx) + 0.5) * dx_p
    y = ((np.arange(ny) + 0.5) * dy_p)[:: -1 if y_desc else 1]

    w = area_weights(grid, x, y)
    np.testing.assert_allclose(np.asarray(w.sum(axis=1)).ravel(), grid.area, rtol=1e-11, atol=1e-11)

    s1, s2 = rng.uniform(0.0, 20.0, (2, ny, nx)), rng.uniform(0.0, 20.0, (2, ny, nx))
    p1, p2 = on_cells(s1, x, y, grid, "area"), on_cells(s2, x, y, grid, "area")
    vol_in = s1.reshape(2, -1).sum(axis=1) * (dx_p * dy_p)
    np.testing.assert_allclose(p1 @ grid.area, vol_in, rtol=1e-11, atol=1e-11)
    p_lin = on_cells(scale * s1 + s2, x, y, grid, "area")
    np.testing.assert_allclose(p_lin, scale * p1 + p2, rtol=1e-11, atol=1e-11)
    p_c = on_cells(np.full((1, ny, nx), const), x, y, grid, "area")
    np.testing.assert_allclose(p_c, const, rtol=1e-11, atol=1e-11)
    assert np.all((p1 >= s1.min() - 1e-11) & (p1 <= s1.max() + 1e-11))
    # Reversing the y axis and its raster rows together leaves every cell value unchanged.
    p1_flip = on_cells(s1[:, ::-1, :], x, y[::-1], grid, "area")
    np.testing.assert_allclose(p1_flip, p1, rtol=1e-11, atol=1e-11)

    # Scenario is idempotent and preserves the annual mean; closure scales linearly with gauge.
    days = np.arange(np.datetime64("2021-01-01"), np.datetime64("2023-01-01"))
    daily = rng.uniform(0.5, 10.0, size=days.size)
    scen = scenario(daily, days)
    np.testing.assert_allclose(scenario(scen, days), scen, rtol=1e-12, atol=1e-12)
    assert float(scen.mean()) == pytest.approx(float(daily.mean()), rel=1e-12)
    win = ("2021-01-01", "2022-12-31")
    assert closure_factor(*win, (days, daily), (days, daily)) == pytest.approx(1.0, rel=1e-12)
    assert closure_factor(*win, (days, scale * daily), (days, daily)) == pytest.approx(
        scale, rel=1e-12
    )


@settings(max_examples=40, deadline=None)
@given(
    precip=_flt(550.0, 2500.0),
    low_p=_flt(10.0, 2500.0),
    temp=_flt(0.0, 20.0),
    k=_flt(0.6, 0.98),
    bfi_lo=_flt(0.15, 0.45),
    bfi_hi=_flt(0.55, 0.9),
    scale=_flt(0.2, 8.0),
    dh=_flt(-200.0, 200.0),
    sy=_flt(0.01, 0.35),
    seed=st.integers(0, 10_000),
)
def test_estimates_satisfy_bounds_eckhardt_chapman_identity_and_wtf_invariance(
    precip, low_p, temp, k, bfi_lo, bfi_hi, scale, dh, sy, seed
):
    rng = np.random.default_rng(seed)

    # Turc (on its humid domain P / L > sqrt(0.1)) and Guttman-Zuckerman bounds.
    t_val = float(turc(np.array([precip]), np.array([temp]))[0])
    t_warm = float(turc(np.array([precip]), np.array([temp + 5.0]))[0])
    gz_val = float(guttman_zuckerman(np.array([low_p]))[0])
    gz_more = float(guttman_zuckerman(np.array([low_p + 100.0]))[0])
    assert 0.0 <= t_warm <= t_val <= precip + 1e-12
    assert 0.0 <= gz_val <= gz_more <= low_p + 100.0 + 1e-12

    # Baseflow filters stay in [0, Q], scale linearly, and Eckhardt(0.5) == Chapman-Maxwell.
    q = rng.uniform(0.1, 20.0, size=30)
    cm, ek_half = chapman_maxwell(q, k), eckhardt(q, k, 0.5)
    ek_lo, ek_hi = eckhardt(q, k, bfi_lo), eckhardt(q, k, bfi_hi)
    assert np.all((cm >= 0.0) & (cm <= q + 1e-12))
    assert np.all((ek_lo >= 0.0) & (ek_lo <= ek_hi + 1e-12) & (ek_hi <= q + 1e-12))
    np.testing.assert_allclose(ek_half, cm, rtol=1e-12, atol=1e-12)
    np.testing.assert_allclose(eckhardt(scale * q, k, bfi_hi), scale * ek_hi, rtol=1e-12)
    assert recession_constant(5.0 * (k ** np.arange(15, dtype=float))) == pytest.approx(
        k, rel=1e-12
    )

    # WTF is datum-invariant, linear in Sy, and recession correction only adds recharge.
    t_idx = np.arange(40, dtype=float)
    head = 10.0 + 2.0 * np.exp(-0.15 * (t_idx % 12)) + 0.3 * np.sin(t_idx / 4.0)
    w_none, w_rec = wtf(head, sy, correction="none"), wtf(head, sy, correction="recession")
    assert np.all(w_none >= 0.0) and np.all(w_rec >= 0.0)
    assert float(w_rec.sum()) >= float(w_none.sum()) - 1e-12
    np.testing.assert_allclose(wtf(head + dh, sy, correction="recession"), w_rec, rtol=1e-10)
    np.testing.assert_allclose(wtf(head, scale * sy, correction="none"), scale * w_none, rtol=1e-12)


@settings(max_examples=35, deadline=None)
@given(
    n_reaches=st.integers(3, 8),
    min_slope=_flt(1e-4, 5e-3),
    incision=_flt(0.1, 1.5),
    dz=_flt(-200.0, 200.0),
    seed=st.integers(0, 10_000),
)
def test_streams_preserve_crossing_length_topological_order_bed_bounds_and_runoff(
    n_reaches, min_slope, incision, dz, seed
):
    rng = np.random.default_rng(seed)
    grid = _regular_grid(4, 4, 25.0, 25.0)
    line = LineString(rng.uniform(2.0, 98.0, size=(3, 2)))
    assume(line.length > 5.0)
    pieces = crossing_pieces(grid, line)
    assert sum(p.length for p in pieces) == pytest.approx(line.length, rel=1e-10)
    assert [p.middle for p in pieces] == sorted(p.middle for p in pieces)

    perm = rng.permutation(n_reaches)
    edges_c = [(i, int(rng.integers(i + 1, n_reaches))) for i in range(n_reaches - 1)]
    rlen_c = rng.uniform(20.0, 50.0, size=n_reaches)
    # Flat ground forces bed_profile to carve a strictly downhill bed inside the sag box.
    top_c = np.full(n_reaches, 100.0)
    inv = np.empty(n_reaches, dtype=int)
    inv[perm] = np.arange(n_reaches)
    nodes = [
        {
            "cellid": (0, int(perm[k])),
            "rlen": float(rlen_c[perm[k]]),
            "rwid": 2.0,
            "rgrd": min_slope,
            "rtp": float(top_c[perm[k]] - incision),
            "area_km2": float(perm[k] + 1),
            "is_headwater": False,
        }
        for k in range(n_reaches)
    ]
    numbered = number_reaches(nodes, [(int(inv[u]), int(inv[v])) for u, v in edges_c], location="t")
    net = freeze_network("s", numbered, rbth=0.5, rhk=1e-5, man=0.03)
    assert net.downstream_increasing
    for i in range(net.n):
        assert all(i in net.upstream_of(int(d)) for d in net.downstream_of(i))

    # Bed profile stays inside every cell box, drops downhill, and shifts with dz.
    botm = (top_c - 20.0)[None, :]
    col = Column(top_c, top_c, botm, np.ones((1, n_reaches), dtype=np.int8))
    kw = dict(min_slope=min_slope, bed_incision=incision, max_bed_sag=5.0, location="t")
    solved = bed_profile(net, col, **kw)
    lo = botm[0, net.cell] + 0.5 + RTP_ABOVE_BOTTOM_M
    assert np.all((solved >= lo - 1e-12) & (solved <= top_c[net.cell] - incision + 1e-12))
    for i in range(net.n):
        for d in net.downstream_of(i):
            drop = min_slope * 0.5 * (net.rlen[i] + net.rlen[int(d)])
            assert solved[i] >= solved[int(d)] + drop - 1e-11

    shifted = [{**r, "rtp": r["rtp"] + dz} for r in numbered]
    net_z = freeze_network("s", shifted, rbth=0.5, rhk=1e-5, man=0.03)
    col_z = Column(top_c + dz, top_c + dz, botm + dz, col.idomain)
    np.testing.assert_allclose(bed_profile(net_z, col_z, **kw), solved + dz, rtol=1e-11, atol=1e-11)

    assert float(forcing_targets("runoff", net).sum()) == pytest.approx(1.0, rel=1e-12)
    assert float(forcing_targets("inflow", net).sum()) == pytest.approx(1.0, rel=1e-12)
    q_in = rng.uniform(0.1, 10.0, size=3)
    (routed,) = route_catchment_runoff([net], q_in)
    np.testing.assert_allclose(routed.runoff.sum(axis=1), q_in, rtol=1e-12)


@settings(max_examples=35, deadline=None)
@given(nrow=st.integers(3, 5), ncol=st.integers(3, 5), seed=st.integers(0, 10_000))
def test_drainage_transfers_follow_first_feature_respect_chd_and_ignore_row_order(nrow, ncol, seed):
    rng = np.random.default_rng(seed)
    n = nrow * ncol
    grid = _regular_grid(nrow, ncol, 10.0, 10.0)
    rows, cols = np.divmod(np.arange(n), ncol)
    surface = 10.0 * rows + 3.0 * cols + rng.uniform(0.0, 0.2, size=n)
    graph = build_downhill_graph(surface, grid.cells, centroids=grid.centres)
    adj = cell_adjacency_from_face_connectivity(grid.cells, n_cells=n)

    lake_map = {0: 0}
    reach_map = {c: idx for idx, c in enumerate(c for c in range(1, min(n, 4)) if c != n - 1)}
    chd = np.zeros(n, dtype=bool)
    if (n - 2) not in reach_map and (n - 2) not in lake_map:
        chd[n - 2] = True
    basin = np.ones(n, dtype=bool)
    basin[n - 1] = False

    drn = np.arange(n, dtype=np.int64)
    trs = drainage_transfers(drn, graph.downstream, chd, basin, adj, surface, reach_map, lake_map)
    by_cell = {int(drn[t.from_id]): (t.to_kind, t.to_id) for t in trs}

    assert (n - 1) not in by_cell and (not chd[n - 2] or (n - 2) not in by_cell)
    assert all(t.from_kind == "drain" and t.rule == "FACTOR" and t.value == 1.0 for t in trs)
    assert by_cell[0] == ("lake", 0)
    assert all(by_cell[rc] == ("reach", i) for rc, i in reach_map.items())

    for c in range(n):
        nxt = int(graph.downstream[c])
        plain = basin[c] and not chd[c] and c not in reach_map and c not in lake_map
        if plain and nxt in adj[c] and basin[nxt]:
            assert by_cell.get(c) == by_cell.get(nxt)

    perm = rng.permutation(n)
    trs_p = drainage_transfers(
        drn[perm], graph.downstream, chd, basin, adj, surface, reach_map, lake_map
    )
    assert {int(drn[perm[t.from_id]]): (t.to_kind, t.to_id) for t in trs_p} == by_cell


@settings(max_examples=40, deadline=None)
@given(
    n_cells=st.integers(4, 15),
    nlay=st.integers(3, 5),
    min_t=_flt(0.1, 1.0),
    a_sc=_flt(0.2, 5.0),
    b_sh=_flt(-50.0, 50.0),
    dz=_flt(-100.0, 100.0),
    seed=st.integers(0, 10_000),
)
def test_lake_bed_reconciliation_preserves_ranks_hypsometry_and_column_regrade_floor(
    n_cells, nlay, min_t, a_sc, b_sh, dz, seed
):
    rng = np.random.default_rng(seed)
    areas = {i: float(rng.uniform(50.0, 200.0)) for i in range(n_cells)}
    total_area = sum(areas.values())
    raw = {i: float(rng.uniform(0.0, 10.0)) for i in range(n_cells)}
    stage, sarea = np.linspace(100.0, 110.0, 6), np.linspace(0.0, total_area, 6)

    carved, _ = reconcile_bed_to_abacus(
        bed_by_cell=raw, area_by_cell=areas, abacus_stage=stage, abacus_sarea=sarea
    )
    aff_raw = {i: a_sc * v + b_sh for i, v in raw.items()}
    carved_aff, _ = reconcile_bed_to_abacus(
        bed_by_cell=aff_raw, area_by_cell=areas, abacus_stage=stage, abacus_sarea=sarea
    )
    for i in range(n_cells):
        assert stage[0] - 1e-12 <= carved[i] <= stage[-1] + 1e-12
        assert carved_aff[i] == pytest.approx(carved[i], rel=1e-12, abs=1e-12)
        assert all(carved[i] <= carved[j] + 1e-12 for j in range(n_cells) if raw[i] < raw[j])

    sim = simulate_abacus(bed_by_cell=carved, area_by_cell=areas, stages=stage)
    ds, dv = np.diff(stage), np.diff(sim["volume"])
    assert np.all(np.diff(sim["sarea"]) >= -1e-12) and np.all(dv >= -1e-12)
    assert np.all(dv >= sim["sarea"][:-1] * ds - 1e-9)
    assert np.all(dv <= sim["sarea"][1:] * ds + 1e-9)
    assert sim["sarea"][-1] == pytest.approx(total_area, rel=1e-12)

    top = 120.0
    botm = top - np.cumsum(rng.uniform(min_t + 1.0, min_t + 8.0, size=nlay))
    occ = int(rng.integers(1, nlay))
    bed = float(rng.uniform(botm[-1] + nlay * min_t, top - nlay * min_t))

    nb = regrade_column_to_bed(
        top=top, botm_col=botm, bed=bed, occupied_layers=occ, min_thickness=min_t
    )
    assert nb[-1] == pytest.approx(botm[-1], rel=1e-12)
    assert nb[occ - 1] == pytest.approx(bed, rel=1e-12)
    assert np.all(np.concatenate([[top], nb[:-1]]) - nb >= min_t - 1e-12)
    nb_z = regrade_column_to_bed(
        top=top + dz, botm_col=botm + dz, bed=bed + dz, occupied_layers=occ, min_thickness=min_t
    )
    np.testing.assert_allclose(nb_z, nb + dz, rtol=1e-11, atol=1e-11)

    nt, ab = regrade_column_active_top(orig_top=top, botm_col=botm, bed=bed, min_thickness=min_t)
    assert nt == pytest.approx(bed, rel=1e-12) and ab[-1] == pytest.approx(botm[-1], rel=1e-12)
    assert np.all(np.concatenate([[nt], ab[:-1]]) - ab >= min_t - 1e-12)
