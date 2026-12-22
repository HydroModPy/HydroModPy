"""Property laws for `hydromodpy/terrain/{network,reaches,corrections,hand}.py` and `mesh/sizing.py`.

Each law checks a topological, geometric, or physical invariant: closure axioms and sign/scale
structure of `terrain/network.py`, downstream-increasing numbering and drainage growth in
`terrain/reaches.py`, non-raising depth-capped idempotent DEM notching in `terrain/corrections.py`,
and HAND shift/scale invariance plus size-field order invariance and monotonicity in `mesh/sizing.py`.
"""

from __future__ import annotations

import geopandas as gpd
import numpy as np
import pytest
from affine import Affine
from hypothesis import given, settings
from hypothesis import strategies as st
from shapely.geometry import LineString, Point, box

from hydromodpy.mesh.inputs import RasterGrid
from hydromodpy.mesh.regular import quad_grid
from hydromodpy.mesh.sizing import (
    OutsideCoarsening,
    SizeTerm,
    build_size_field,
)
from hydromodpy.terrain.corrections import Channel, Crossings, notch
from hydromodpy.terrain.dem import Raster
from hydromodpy.terrain.hand import height_above_stream
from hydromodpy.terrain.network import (
    build_network_geometry,
    build_simulated_network,
    downstream_closure,
    score_on_geometry,
)
from hydromodpy.terrain.reaches import reach_network
from hydromodpy.terrain.routing import build_downslope_metric

FINITE = {"allow_nan": False, "allow_infinity": False}


def _quad_arrays(nrow: int, ncol: int, dx: float = 20.0):
    vertices, cells = quad_grid(nrow, ncol, dx, dx, 0.0, 0.0)
    return vertices, cells, vertices[cells].mean(axis=1), np.full(cells.shape[0], dx * dx)


@settings(max_examples=35, deadline=None)
@given(
    nrow=st.integers(3, 5),
    ncol=st.integers(3, 5),
    dx=st.floats(10.0, 100.0, **FINITE),
    scale=st.floats(0.2, 10.0, **FINITE),
    seed=st.integers(0, 10_000),
)
def test_terrain_network_closure_axioms_sign_structure_and_spatial_scale_invariance(
    nrow, ncol, dx, scale, seed
):
    rng = np.random.default_rng(seed)
    n = nrow * ncol
    _, cells, centres, areas = _quad_arrays(nrow, ncol, dx)
    rows, cols = np.divmod(np.arange(n), ncol)
    surface = 10.0 * rows + 3.0 * cols + rng.uniform(0.0, 0.2, size=n)
    metric = build_downslope_metric(surface, cells, centroids=centres)

    # Downstream closure is extensive, idempotent, and distributes over set union.
    m1, m2 = rng.random(n) < 0.2, rng.random(n) < 0.2
    c1, c2 = downstream_closure(metric, m1), downstream_closure(metric, m2)
    assert np.all(c1[m1])
    np.testing.assert_array_equal(downstream_closure(metric, c1), c1)
    np.testing.assert_array_equal(downstream_closure(metric, m1 | m2), c1 | c2)

    # Mid-slope seed ensures strictly non-empty upstream excess and downstream sub-network.
    seed_obs = np.zeros(n, dtype=bool)
    seed_obs[(nrow // 2) * ncol + (ncol // 2)] = True
    obs = downstream_closure(metric, seed_obs)

    geom = build_network_geometry(
        topography=surface,
        face_node_connectivity=cells,
        cell_centroids=centres,
        cell_area_m2=areas,
        mean_recharge_m_s=1e-8,
        tau_specific_ratio=0.5,
        observed=obs,
    )

    high = 10.0 * geom.threshold_m3_s + 1.0
    res_exact = score_on_geometry(
        build_simulated_network(
            np.where(obs, high, 0.0), threshold_m3_s=geom.threshold_m3_s, metric=geom.metric
        ),
        geom,
    )
    assert res_exact.signed_gap == pytest.approx(0.0, abs=1e-12)
    assert res_exact.components["D_optim"] == pytest.approx(0.0, abs=1e-12)
    assert res_exact.components["n_excess"] == 0.0 and res_exact.components["n_missing"] == 0.0

    # Over-extended simulated network gives J_signed > 0; under-extended (outlet only) gives < 0.
    res_over = score_on_geometry(
        build_simulated_network(high, threshold_m3_s=geom.threshold_m3_s, metric=geom.metric), geom
    )
    assert (
        res_over.components["D_os"] == pytest.approx(0.0, abs=1e-12) and res_over.signed_gap > 0.0
    )

    outlet_only = np.zeros(n, dtype=float)
    outlet_only[geom.outlet] = high[geom.outlet]
    res_under = score_on_geometry(
        build_simulated_network(
            outlet_only, threshold_m3_s=geom.threshold_m3_s, metric=geom.metric
        ),
        geom,
    )
    assert (
        res_under.components["D_so"] == pytest.approx(0.0, abs=1e-12) and res_under.signed_gap < 0.0
    )

    # Spatial scaling multiplies distances by `scale` and keeps dimensionless `r_optim` invariant.
    geom_s = build_network_geometry(
        topography=surface,
        face_node_connectivity=cells,
        cell_centroids=centres * scale,
        cell_area_m2=areas * (scale**2),
        mean_recharge_m_s=1e-8,
        tau_specific_ratio=0.5,
        observed=obs,
    )
    res_over_s = score_on_geometry(
        build_simulated_network(
            high * (scale**2), threshold_m3_s=geom_s.threshold_m3_s, metric=geom_s.metric
        ),
        geom_s,
    )
    assert res_over_s.signed_gap == pytest.approx(scale * res_over.signed_gap, rel=1e-10)
    assert res_over_s.components["r_optim"] == pytest.approx(
        res_over.components["r_optim"], rel=1e-10
    )


@settings(max_examples=35, deadline=None)
@given(
    trunk_len=st.integers(4, 10),
    branch_len=st.integers(2, 5),
    res=st.floats(5.0, 50.0, **FINITE),
    min_slope=st.floats(1e-4, 1e-2, **FINITE),
    dz=st.floats(-300.0, 300.0, **FINITE),
    tx=st.floats(-1e5, 1e5, **FINITE),
    ty=st.floats(-1e5, 1e5, **FINITE),
    seed=st.integers(0, 10_000),
)
def test_reaches_are_acyclic_downstream_ordered_monotone_in_area_and_shift_invariant(
    trunk_len, branch_len, res, min_slope, dz, tx, ty, seed
):
    rng = np.random.default_rng(seed)
    join_col = trunk_len // 2
    nrow, ncol = branch_len + 2, trunk_len
    d8, link_id = np.zeros((nrow, ncol), dtype=int), np.zeros((nrow, ncol), dtype=int)
    acc = np.zeros((nrow, ncol), dtype=float)
    r_main = nrow - 1

    # Y-shaped D8 channel tree: upper trunk (1) + tributary (2) -> lower trunk (3).
    for c in range(join_col):
        d8[r_main, c], link_id[r_main, c], acc[r_main, c] = 2, 1, float(c + 1)
    for r in range(r_main):
        d8[r, join_col], link_id[r, join_col], acc[r, join_col] = 8, 2, float(r + 1)
    for c in range(join_col, ncol):
        d8[r_main, c] = 2 if c < ncol - 1 else 0
        link_id[r_main, c] = 3
        acc[r_main, c] = float(join_col + r_main + (c - join_col + 1))

    rr, cc = np.mgrid[0:nrow, 0:ncol]
    # Gentle slope plus noise exercises the min_slope floor on flat or reverse-graded links.
    top_dem = (
        200.0 + 0.02 * (r_main - rr) + 0.02 * (ncol - 1 - cc) + rng.uniform(-0.5, 0.5, (nrow, ncol))
    )
    transform = Affine(res, 0.0, 0.0, 0.0, -res, nrow * res)
    kw = dict(link_id=link_id, d8=d8, acc=acc, crs_wkt="", dem_res_m=res, min_slope=min_slope)

    reaches = reach_network(top_dem=top_dem, transform=transform, **kw).reaches
    assert len(reaches) == 3

    for idx, reach in enumerate(reaches):
        assert reach.ifno == idx
        assert (
            reach.rlen >= res - 1e-12 and reach.rgrd >= min_slope - 1e-12 and reach.area_km2 > 0.0
        )
        for d in reach.downstream:
            assert d > reach.ifno and reach.ifno in reaches[d].upstream
            assert reaches[d].area_km2 >= reach.area_km2 - 1e-12
        assert all(reach.ifno in reaches[u].downstream for u in reach.upstream)

    # Vertical shift moves rtp by dz only; horizontal shift preserves every scalar attribute.
    reaches_z = reach_network(top_dem=top_dem + dz, transform=transform, **kw).reaches
    reaches_xy = reach_network(
        top_dem=top_dem, transform=Affine(res, 0.0, tx, 0.0, -res, nrow * res + ty), **kw
    ).reaches
    for r0, rz, rxy in zip(reaches, reaches_z, reaches_xy, strict=True):
        assert rz.rtp == pytest.approx(r0.rtp + dz, rel=1e-11, abs=1e-11)
        assert rz.rlen == pytest.approx(r0.rlen, rel=1e-12) and rz.rgrd == pytest.approx(
            r0.rgrd, rel=1e-12
        )
        assert (rz.upstream, rz.downstream) == (r0.upstream, r0.downstream)
        assert rxy.rlen == pytest.approx(r0.rlen, rel=1e-11) and rxy.rgrd == pytest.approx(
            r0.rgrd, rel=1e-11
        )
        assert rxy.area_km2 == pytest.approx(r0.area_km2, rel=1e-12)


@settings(max_examples=30, deadline=None)
@given(
    bump_h=st.floats(0.2, 6.0, **FINITE),
    max_depth=st.floats(0.5, 5.0, **FINITE),
    dz=st.floats(-200.0, 200.0, **FINITE),
    guarded=st.booleans(),
)
def test_notch_never_raises_dem_respects_max_depth_guards_dams_and_is_idempotent(
    bump_h, max_depth, dz, guarded
):
    nrow, ncol, res, r0, c_cross = 7, 15, 10.0, 3, 7
    rr, cc = np.mgrid[0:nrow, 0:ncol]
    raw = (100.0 + 1.0 * np.abs(rr - r0) + 0.5 * (ncol - 1 - cc)).astype(float)
    raw[r0 - 1 : r0 + 2, c_cross] += bump_h
    raw[0, 0] = -9999.0

    transform = (res, 0.0, 0.0, 0.0, -res, nrow * res)
    dem = Raster(raw, transform, "EPSG:2154", -9999.0)
    streams = np.zeros((nrow, ncol), dtype=bool)
    streams[r0, :] = True
    pointer = np.zeros((nrow, ncol), dtype=int)
    pointer[r0, :-1] = 2
    acc = np.zeros((nrow, ncol), dtype=float)
    acc[r0, :] = np.arange(1, ncol + 1, dtype=float)

    y_ch, x_cross = (nrow - r0 - 0.5) * res, (c_cross + 0.5) * res
    net_gdf = gpd.GeoDataFrame(
        geometry=[LineString([(0.5 * res, y_ch), ((ncol - 0.5) * res, y_ch)])], crs="EPSG:2154"
    )
    channel = Channel(streams, pointer, acc, net_gdf, catchment_area_km2=1.0)
    rows_x = [{"kind": "road", "name": "R1", "geometry": Point(x_cross, y_ch)}]
    if guarded:
        rows_x.append({"kind": "dam", "name": "D1", "geometry": Point(x_cross, y_ch)})
    crossings = gpd.GeoDataFrame(rows_x, crs="EPSG:2154")
    opts = Crossings(notch_width=20.0, bed_reach=40.0, max_depth=max_depth, snap_radius=20.0)

    notched, footprint, report = notch(dem, crossings, channel, opts)
    out, valid = notched.values, raw != -9999.0

    # Nodata is untouched; valid DEM never rises and never lowers beyond max_depth.
    assert out[0, 0] == -9999.0
    assert np.all(out[valid] <= raw[valid] + 1e-12)
    assert np.all(raw[valid] - out[valid] <= max_depth + 1e-12)
    assert report.pixels_lowered == int(footprint.sum())

    if guarded:
        assert report.pixels_lowered == 0 and report.skipped.get("dam_or_weir", 0) == 1
        np.testing.assert_array_equal(out, raw)
        return

    assert report.pixels_lowered > 0
    assert raw[r0, c_cross] - out[r0, c_cross] == pytest.approx(min(bump_h, max_depth), abs=1e-9)

    raw_z = np.where(valid, raw + dz, -9999.0)
    notched_z, foot_z, _ = notch(
        Raster(raw_z, transform, "EPSG:2154", -9999.0), crossings, channel, opts
    )
    np.testing.assert_array_equal(foot_z, footprint)
    np.testing.assert_allclose(notched_z.values[valid], out[valid] + dz, rtol=1e-11, atol=1e-11)

    if bump_h <= max_depth - 1e-3:
        _, foot2, report2 = notch(notched, crossings, channel, opts)
        assert report2.pixels_lowered == 0 and not foot2.any()


@settings(max_examples=35, deadline=None)
@given(
    nrow=st.integers(5, 10),
    ncol=st.integers(5, 10),
    dx=st.floats(5.0, 50.0, **FINITE),
    scale=st.floats(0.2, 10.0, **FINITE),
    dz=st.floats(-500.0, 500.0, **FINITE),
    h0=st.floats(60.0, 150.0, **FINITE),
    size_a=st.floats(15.0, 45.0, **FINITE),
    size_b=st.floats(15.0, 45.0, **FINITE),
    seed=st.integers(0, 10_000),
)
def test_sizing_hand_shift_scale_invariance_and_field_order_and_monotonicity(
    nrow, ncol, dx, scale, dz, h0, size_a, size_b, seed
):
    rng = np.random.default_rng(seed)
    rr, cc = np.mgrid[0:nrow, 0:ncol]
    stream_col = ncol // 2
    z = (
        100.0
        + 2.0 * np.abs(cc - stream_col)
        + 0.5 * (nrow - 1 - rr)
        + rng.uniform(0.0, 1.5, (nrow, ncol))
    )
    streams = np.zeros((nrow, ncol), dtype=bool)
    streams[:, stream_col] = True

    h = height_above_stream(z, streams, dx, dx)
    assert np.all(h[streams] == 0.0) and np.all(h[np.isfinite(h)] >= 0.0)
    np.testing.assert_allclose(
        height_above_stream(z + dz, streams, dx, dx), h, rtol=1e-11, atol=1e-11
    )
    np.testing.assert_allclose(
        height_above_stream(z, streams, scale * dx, scale * dx), h, rtol=1e-11, atol=1e-11
    )

    rg = RasterGrid(0.0, 200.0, 0.0, 200.0, 10.0, 10.0, 20, 20, None)
    t_a = SizeTerm("a", box(20.0, 20.0, 70.0, 70.0), size_a, 40.0)
    t_b = SizeTerm("b", box(120.0, 120.0, 170.0, 170.0), size_b, 40.0)
    outside = OutsideCoarsening(box(0.0, 0.0, 180.0, 180.0), 2.0, 60.0)

    f_ab = build_size_field(rg, h0, 10.0, [t_a, t_b], outside, 0.5).values
    f_ba = build_size_field(rg, h0, 10.0, [t_b, t_a], outside, 0.5).values
    f_a = build_size_field(rg, h0, 10.0, [t_a], outside, 0.5).values
    f_hi = build_size_field(rg, h0 + 20.0, 10.0, [t_a, t_b], outside, 0.5).values

    np.testing.assert_array_equal(f_ab, f_ba)
    assert np.all(f_ab <= f_a + 1e-12) and np.all(f_ab <= f_hi + 1e-12)
    assert np.all((f_ab >= 10.0 - 1e-12) & (f_ab <= 2.0 * h0 + 1e-12))
