"""The stream network criterion on arrays, and the yearly extent masks: the laws.

The bench is a small valley on a quad mesh: the surface is `100 - row + 2 |col - 3|`, so
water runs along column 3 towards the last row and every receiver is known by hand. The tests
check the laws of the criterion: the seepage threshold is strict, the closure follows the
receivers and holds its seeds, the two distances and the signed gap satisfy
`J_signed = D_so - D_os`, `D_optim = (D_so + D_os) / 2`, identical networks give a zero gap,
an empty network gives the negative cap, and the extent masks keep the minimal inside the
maximal.
"""

from __future__ import annotations

import math
import warnings

import numpy as np
import pytest

from hydromodpy.errors import TerrainError
from hydromodpy.terrain import network as N
from hydromodpy.terrain import network_extent as E

N_ROWS, N_COLS, CELL, AXIS = 9, 7, 10.0, 3


def _quad_mesh(nrow, ncol, size):
    per_row = ncol + 1
    corner = (np.arange(nrow)[:, None] * per_row + np.arange(ncol)[None, :]).reshape(-1)
    conn = np.column_stack([corner, corner + 1, corner + per_row + 1, corner + per_row])
    centres = np.column_stack(
        [
            ((np.arange(ncol) + 0.5) * size)[None, :].repeat(nrow, 0).ravel(),
            ((np.arange(nrow) + 0.5) * size)[:, None].repeat(ncol, 1).ravel(),
        ]
    )
    return conn, centres


def _valley():
    rows = np.arange(N_ROWS)[:, None]
    cols = np.arange(N_COLS)[None, :]
    top = (100.0 - rows + 2.0 * np.abs(cols - AXIS)).reshape(-1)
    conn, centres = _quad_mesh(N_ROWS, N_COLS, CELL)
    return top, conn, centres, np.full(top.size, CELL * CELL)


def _cell(row, col):
    return row * N_COLS + col


def _axis_map(first_row=3):
    mask = np.zeros(N_ROWS * N_COLS, dtype=bool)
    for row in range(first_row, N_ROWS):
        mask[_cell(row, AXIS)] = True
    return mask


def _release_stack(n_times=24, seed=7):
    rng = np.random.Generator(np.random.PCG64(seed))
    base = rng.random((n_times, N_ROWS * N_COLS))
    season = 0.5 + 0.5 * np.sin(np.linspace(0, 4 * np.pi, n_times))[:, None]
    return np.where(base * season > 0.3, 1.0e-6 * base, 0.0)


def _geometry(**kw):
    top, conn, centres, area = _valley()
    args = dict(
        topography=top,
        face_node_connectivity=conn,
        cell_centroids=centres,
        cell_area_m2=area,
        mean_recharge_m_s=1e-9,
        tau_specific_ratio=1.0,
        observed=_axis_map(),
    )
    args.update(kw)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return N.build_network_geometry(**args)


# 1. The simulated network.


def test_threshold_is_a_specific_flux():
    # doubling the cell area doubles the threshold: the ratio is per m2
    t = N.specific_seepage_threshold(np.array([1.0, 4.0]), 2e-9, ratio=0.5)
    assert t.tolist() == [1e-9, 4e-9]


def test_seepage_is_strict_and_the_stack_reads_its_last_row():
    geometry = _geometry()
    threshold, metric = geometry.threshold_m3_s, geometry.metric
    release = _release_stack()[-1]
    equal = N.build_simulated_network(threshold.copy(), threshold_m3_s=threshold, metric=metric)
    assert not equal.seepage.any()
    above = N.build_simulated_network(
        np.nextafter(threshold, np.inf), threshold_m3_s=threshold, metric=metric
    )
    assert above.seepage.sum() == metric.graph.active.sum()
    stack = np.vstack([release * 0.0, release])
    last = N.build_simulated_network(stack, threshold_m3_s=threshold, metric=metric)
    one = N.build_simulated_network(release, threshold_m3_s=threshold, metric=metric)
    assert np.array_equal(last.network, one.network)


def test_closure_holds_its_seeds_and_follows_the_receivers():
    geometry = _geometry()
    metric = geometry.metric
    release = _release_stack()[-1]
    simulated = N.build_simulated_network(
        release, threshold_m3_s=geometry.threshold_m3_s, metric=metric
    )
    assert np.all(simulated.network[simulated.seepage])
    closure = N.downstream_closure(metric, simulated.seepage)
    assert np.array_equal(closure, simulated.network)
    receiver = metric.graph.downstream
    for cell in np.flatnonzero(closure):
        assert receiver[cell] < 0 or closure[receiver[cell]]


def test_closure_is_monotone_in_its_seeds():
    geometry = _geometry()
    metric = geometry.metric
    a = np.zeros(N_ROWS * N_COLS, dtype=bool)
    a[_cell(0, AXIS)] = True
    b = np.zeros(N_ROWS * N_COLS, dtype=bool)
    b[_cell(2, 0)] = True
    both = N.downstream_closure(metric, a | b)
    assert np.all(both[N.downstream_closure(metric, a)])
    assert np.all(both[N.downstream_closure(metric, b)])


# 2. The static geometry.


def test_geometry_holds_the_outlet_and_a_closed_catchment():
    geometry = _geometry(delineated_outlet_xy=(35.0, 85.0))
    assert geometry.outlet == _cell(N_ROWS - 1, AXIS)
    assert geometry.catchment[geometry.outlet]
    assert np.all(geometry.observed <= geometry.metric.graph.active)
    assert geometry.h_obs_m == CELL
    # the sealed distance vanishes on the outlet and on the map
    assert geometry.distance_to_observed[geometry.outlet] == 0.0
    assert np.all(geometry.distance_to_observed[geometry.observed] == 0.0)
    # the catchment is every cell whose descent reaches the outlet
    reach = np.isfinite(geometry.distance_to_observed_raw) | geometry.observed
    assert np.all(geometry.catchment <= reach | geometry.observed)


def test_water_bodies_join_the_target_and_leave_the_supports():
    lake = np.zeros(N_ROWS * N_COLS, dtype=bool)
    lake[[_cell(6, 2), _cell(6, 3)]] = True
    geometry = _geometry(excluded=lake, delineated_outlet_xy=(35.0, 85.0))
    assert np.all(geometry.distance_to_observed[lake] == 0.0)
    assert not N.scored_cells(geometry)[lake].any()
    release = _release_stack()[-1]
    simulated = N.build_simulated_network(
        release, threshold_m3_s=geometry.threshold_m3_s, metric=geometry.metric
    )
    supports = N.criterion_supports(
        simulated=simulated,
        observed=geometry.observed,
        catchment=geometry.catchment,
        active=geometry.metric.graph.active,
        excluded=geometry.excluded,
    )
    assert not supports.keep[lake].any()
    assert not supports.support_so[lake].any()
    assert not supports.support_os[lake].any()
    # the three classes partition the supports
    assert np.all(supports.valid == supports.support_so & geometry.observed)
    assert np.all(supports.excess == supports.support_so & ~geometry.observed)
    assert np.all(supports.missing == supports.support_os & ~simulated.network)


def test_validity_length_follows_eq_4():
    rows = [
        N.resolve_validity_length(h_obs_m=10.0),
        N.resolve_validity_length(h_obs_m=10.0, accuracy_m=30.0),
        N.resolve_validity_length(h_obs_m=10.0, accuracy_m=5.0),
        N.resolve_validity_length(h_obs_m=10.0, declared_m=7.0),
    ]
    assert [(r.length_m, r.provenance) for r in rows] == [
        (20.0, "auto"),
        (60.0, "declared_accuracy"),
        (20.0, "auto"),
        (7.0, "user"),
    ]
    assert [r.code for r in rows] == [0.0, 2.0, 0.0, 3.0]


def test_neighbour_spacing_is_the_cell_size():
    _, conn, centres, _ = _valley()
    assert N.neighbour_spacing_m(centres, conn) == CELL
    assert N.neighbour_spacing_m(centres, conn, touching=_axis_map()) == CELL
    assert (
        N.observed_cell_size_m(
            centres, conn, observed=_axis_map(), catchment=np.ones(centres.shape[0], bool)
        )
        == CELL
    )
    one_conn = conn[:1]
    with pytest.raises(TerrainError) as err:
        N.neighbour_spacing_m(centres[:1], one_conn)
    assert err.value.code == "E1002"


def test_open_water_mask():
    assert N.open_water_mask(None, 5) is None
    assert N.open_water_mask([-1, 9], 5) is None
    assert N.open_water_mask([4, 1, 1, 7], 5).tolist() == [False, True, False, False, True]


def test_share_outside_is_a_share():
    geometry = _geometry()
    release = _release_stack()[-1]
    simulated = N.build_simulated_network(
        release, threshold_m3_s=geometry.threshold_m3_s, metric=geometry.metric
    )
    share = N.share_outside(geometry.observed, simulated.network, geometry)
    assert 0.0 <= share <= 1.0
    empty = N.share_outside(np.zeros(N_ROWS * N_COLS, bool), simulated.network, geometry)
    assert math.isnan(empty)


# 3. The signed-gap cost.


def _scored(**kw):
    geometry = _geometry(**kw)
    release = _release_stack()[-1]
    simulated = N.build_simulated_network(
        release, threshold_m3_s=geometry.threshold_m3_s, metric=geometry.metric
    )
    return geometry, simulated, N.score_on_geometry(simulated, geometry)


def test_the_gap_is_the_difference_of_the_two_distances():
    _, _, scored = _scored()
    c = scored.components
    assert c["J_signed"] == pytest.approx(c["D_so"] - c["D_os"])
    assert c["J"] == abs(c["J_signed"])
    assert c["D_optim"] == pytest.approx(0.5 * (c["D_so"] + c["D_os"]))
    assert c["r_optim"] == pytest.approx(c["D_optim"] / c["h_obs"])
    assert scored.status == "ok"
    pair = N.weighted_pair(scored)
    assert pair[1] == c["D_os"]
    assert pair[0] - pair[1] == scored.signed_gap


def test_identical_networks_give_a_zero_gap():
    geometry = _geometry()
    simulated = N.SimulatedNetwork(
        seepage=geometry.observed.copy(),
        network=geometry.observed.copy(),
        threshold_m3_s=geometry.threshold_m3_s,
    )
    scored = N.score_on_geometry(simulated, geometry)
    assert scored.signed_gap == pytest.approx(0.0)
    assert scored.components["D_so"] == pytest.approx(0.0)
    assert scored.components["D_os"] == pytest.approx(0.0)


def test_an_empty_network_gives_the_negative_cap():
    geometry = _geometry(mean_recharge_m_s=1.0)
    simulated = N.build_simulated_network(
        _release_stack()[-1], threshold_m3_s=geometry.threshold_m3_s, metric=geometry.metric
    )
    scored = N.score_on_geometry(simulated, geometry)
    assert scored.status == "empty_network"
    assert scored.signed_gap == -geometry.saturation_cap_m
    assert math.isnan(scored.components["D_so"])
    assert math.isnan(simulated.continuity)
    pair = N.weighted_pair(scored)
    assert pair[0] - pair[1] == scored.signed_gap


def test_the_area_weighting_stays_a_mean_distance():
    geometry = _geometry()
    release = _release_stack()[-1]
    simulated = N.build_simulated_network(
        release, threshold_m3_s=geometry.threshold_m3_s, metric=geometry.metric
    )
    by_cell = N.score_on_geometry(simulated, geometry)
    by_area = N.score_on_geometry(simulated, geometry, weighting="area")
    assert by_area.components["D_so"] >= 0.0
    assert (
        by_cell.signed_gap != by_area.signed_gap
        or by_area.components["D_so"] == by_cell.components["D_so"]
    )


def test_with_suffix_renames_the_components():
    _, _, scored = _scored()
    renamed = N.with_suffix(scored.components, "_maximal")
    assert set(renamed) == {f"{key}_maximal" for key in scored.components}


# 4. Flowing cells and the extent masks.


def test_flowing_cells_laws():
    geometry = _geometry()
    state = E.flowing_cells(
        _release_stack(), threshold_m3_s=geometry.threshold_m3_s, metric=geometry.metric
    )
    assert not (state.seepage & ~state.flowing).any()
    receiver = geometry.metric.graph.downstream
    for row in range(state.flowing.shape[0]):
        for cell in np.flatnonzero(state.flowing[row]):
            assert receiver[cell] < 0 or state.flowing[row][receiver[cell]]
    # a visible discharge can only shrink the geometric closure
    geometric = E.flowing_cells(
        _release_stack(), threshold_m3_s=geometry.threshold_m3_s, metric=geometry.metric
    )
    absolute = E.flowing_cells(
        _release_stack(),
        threshold_m3_s=geometry.threshold_m3_s,
        metric=geometry.metric,
        visible_discharge_m3_s=1e-3,
    )
    assert np.all(absolute.flowing <= geometric.flowing)
    share = E.flowing_cells(
        _release_stack(),
        threshold_m3_s=geometry.threshold_m3_s,
        metric=geometry.metric,
        outlet_share=0.99,
        outlet=geometry.outlet,
    )
    assert np.all(share.flowing <= geometric.flowing)
    # one timestep in, one mask out
    single = E.flowing_cells(
        _release_stack()[-1], threshold_m3_s=geometry.threshold_m3_s, metric=geometry.metric
    )
    assert single.flowing.shape == (N_ROWS * N_COLS,)
    assert np.array_equal(single.flowing, state.flowing[-1])


def _years_two():
    edges = np.arange("2001-01", "2003-01", dtype="datetime64[M]").astype("datetime64[ns]")
    return np.append(edges, np.datetime64("2003-01-01", "ns"))


def test_calendar_years_keeps_only_the_complete_years():
    years = E.calendar_years(_years_two())
    assert list(years.years) == [2001, 2002]
    assert np.concatenate(years.steps).tolist() == list(range(24))
    assert years.n_steps.tolist() == [12, 12]
    assert years.incomplete == () and years.outside_window == ()
    # a run that starts mid-2000 and ends mid-2004 leaves 2000 and 2004 incomplete
    edges = np.append(
        np.arange("2000-07", "2004-03", dtype="datetime64[M]"), np.datetime64("2004-03")
    ).astype("datetime64[ns]")
    found = E.calendar_years(edges)
    assert list(found.years) == [2001, 2002, 2003]
    assert list(found.incomplete) == [2000, 2004]
    # a scoring window leaves complete years out
    windowed = E.calendar_years(edges, window=("2002-01-01", "2002-12-31"))
    assert list(windowed.years) == [2002]
    assert list(windowed.outside_window) == [2001, 2003]
    assert E.calendar_years(["2000-01-01"]).years == ()


def test_yearly_counts_are_bounded_by_the_year_and_hold_the_seepage():
    geometry = _geometry()
    years = E.calendar_years(_years_two())
    counts = E.yearly_flow_counts(
        _release_stack(),
        years=years,
        threshold_m3_s=geometry.threshold_m3_s,
        metric=geometry.metric,
    )
    assert counts.flowing.shape == (2, N_ROWS * N_COLS)
    assert np.all(counts.flowing <= counts.n_steps[:, None])
    assert np.all(counts.flowing >= counts.seepage)
    assert counts.years == (2001, 2002)


def test_extent_masks_keep_the_minimal_inside_the_maximal():
    geometry = _geometry()
    years = E.calendar_years(_years_two())
    counts = E.yearly_flow_counts(
        _release_stack(),
        years=years,
        threshold_m3_s=geometry.threshold_m3_s,
        metric=geometry.metric,
    )
    masks = E.extent_masks(counts, maximal_flowing_steps=4, minimal_dry_steps=7, year_quorum=0.5)
    assert not (masks.minimal & ~masks.maximal).any()
    assert not (masks.yearly_minimal & ~masks.yearly_maximal).any()
    assert not (masks.maximal_seepage & ~masks.maximal).any()
    # the climatological mask is the quorum of the yearly ones
    assert np.array_equal(masks.maximal, masks.yearly_maximal.sum(axis=0) >= masks.n_years_required)
    assert masks.n_years_required == 1
    # a cell of the maximal mask flowed at least 4 steps in at least one year
    assert np.all(counts.flowing[:, masks.maximal].max(axis=0) >= 4)
    # extent_network picks one bound and one year
    network = E.extent_network(masks, "maximal", threshold_m3_s=geometry.threshold_m3_s, year=2002)
    assert np.array_equal(network.network, masks.yearly_maximal[1])
    assert np.array_equal(network.threshold_m3_s, geometry.threshold_m3_s)
    clim = E.extent_network(masks, "minimal", threshold_m3_s=geometry.threshold_m3_s)
    assert np.array_equal(clim.network, masks.minimal)


def test_step_rules_and_durations():
    assert E.flowing_steps(None, 30.0) == 1
    assert E.dry_steps(None, 30.0) == 1
    assert E.flowing_steps(45.0, 30.0) == 2  # rounded up
    assert E.dry_steps(45.0, 30.0) == 1  # rounded down
    assert E.flowing_steps(0.0, 7.0) == 1
    assert E.dry_steps(0.0, 7.0) == 0
    assert E.flowing_steps(30.0, 30.4375) == 1
    assert E.parse_extent_duration("30 d") == 30.0
    assert E.parse_extent_duration("1 month") == pytest.approx(365.25 / 12.0)
    assert E.parse_extent_duration(None) is None
    assert [E.quorum_count(n, q) for n, q in [(1, 0.5), (3, 0.5), (4, 0.6), (10, 1.0)]] == [
        1,
        2,
        3,
        10,
    ]
    assert E.extent_step_problems([12, 12], maximal_flowing_steps=2, minimal_dry_steps=3) == []
    assert E.extent_step_problems([], maximal_flowing_steps=1, minimal_dry_steps=1) != []


# Refusals: one input per row.


def _metric():
    return _geometry().metric


def _counts(n=12):
    return E.YearlyFlowCounts(
        years=(2001,),
        n_steps=np.array([n]),
        flowing=np.zeros((1, N_ROWS * N_COLS), dtype=np.int32),
        seepage=np.zeros((1, N_ROWS * N_COLS), dtype=np.int32),
    )


def _masks():
    flat = np.zeros(N_ROWS * N_COLS, bool)
    return E.ExtentMasks(
        (2001,), 1, flat, flat, flat, flat, flat[None], flat[None], flat[None], flat[None]
    )


REFUSALS = [
    (
        "negative ratio",
        lambda: N.specific_seepage_threshold(np.ones(2), 1e-9, ratio=-1.0),
        "E1003",
    ),
    (
        "negative recharge",
        lambda: N.specific_seepage_threshold(np.ones(2), -1.0, ratio=1.0),
        "E1003",
    ),
    (
        "mask size",
        lambda: N.downstream_closure(_metric(), np.zeros(3, bool)),
        "E1003",
    ),
    (
        "flux size",
        lambda: N.build_simulated_network(
            np.zeros(5), threshold_m3_s=np.zeros(N_ROWS * N_COLS), metric=_metric()
        ),
        "E1003",
    ),
    (
        "flux rank",
        lambda: N.build_simulated_network(
            np.zeros((2, 2, 2)), threshold_m3_s=np.zeros(N_ROWS * N_COLS), metric=_metric()
        ),
        "E1003",
    ),
    (
        "threshold size",
        lambda: N.build_simulated_network(
            np.zeros(N_ROWS * N_COLS), threshold_m3_s=np.zeros(4), metric=_metric()
        ),
        "E1003",
    ),
    (
        "map off the domain",
        lambda: _geometry(observed=np.zeros(N_ROWS * N_COLS, bool)),
        "E1002",
    ),
    (
        "empty catchment polygon",
        lambda: _geometry(delineated_catchment=np.zeros(N_ROWS * N_COLS, bool)),
        "E1002",
    ),
    (
        "both visible flows",
        lambda: E.flowing_cells(
            np.zeros(N_ROWS * N_COLS),
            threshold_m3_s=np.zeros(N_ROWS * N_COLS),
            metric=_metric(),
            visible_discharge_m3_s=1.0,
            outlet_share=0.1,
        ),
        "E1003",
    ),
    (
        "share above one",
        lambda: E.flowing_cells(
            np.zeros(N_ROWS * N_COLS),
            threshold_m3_s=np.zeros(N_ROWS * N_COLS),
            metric=_metric(),
            outlet_share=2.0,
        ),
        "E1003",
    ),
    (
        "share without outlet",
        lambda: E.flowing_cells(
            np.zeros(N_ROWS * N_COLS),
            threshold_m3_s=np.zeros(N_ROWS * N_COLS),
            metric=_metric(),
            outlet_share=0.1,
        ),
        "E1003",
    ),
    (
        "flux shape",
        lambda: E.flowing_cells(
            np.zeros((2, 2, 2)), threshold_m3_s=np.zeros(N_ROWS * N_COLS), metric=_metric()
        ),
        "E1003",
    ),
    (
        "bad window",
        lambda: E.calendar_years(_years_two(), window=("2002-01-01", "2001-01-01")),
        "E1003",
    ),
    (
        "window not a date",
        lambda: E.calendar_years(_years_two(), window=("soon", None)),
        "E1003",
    ),
    (
        "bounds not increasing",
        lambda: E.calendar_years(np.array(["2001-02-01", "2001-01-01"], dtype="datetime64[ns]")),
        "E1003",
    ),
    (
        "stack beyond the calendar",
        lambda: E.yearly_flow_counts(
            np.zeros((3, N_ROWS * N_COLS)),
            years=E.calendar_years(_years_two()),
            threshold_m3_s=np.zeros(N_ROWS * N_COLS),
            metric=_metric(),
        ),
        "E1003",
    ),
    ("bare duration", lambda: E.parse_extent_duration("30"), "E1003"),
    ("duration not text", lambda: E.parse_extent_duration(30), "E1003"),
    ("negative duration", lambda: E.parse_extent_duration("-2 d"), "E1003"),
    ("zero step", lambda: E.flowing_steps(3.0, 0.0), "E1003"),
    ("quorum range", lambda: E.quorum_count(3, 0.0), "E1003"),
    ("quorum without years", lambda: E.quorum_count(0, 0.5), "E1003"),
    (
        "bound name",
        lambda: E.extent_network(_masks(), "middle", threshold_m3_s=np.zeros(N_ROWS * N_COLS)),
        "E1003",
    ),
    (
        "rules unreadable",
        lambda: E.extent_masks(_counts(), maximal_flowing_steps=13, minimal_dry_steps=0),
        "E1002",
    ),
]


@pytest.mark.parametrize(("label", "call", "code"), REFUSALS, ids=[row[0] for row in REFUSALS])
def test_refusals(label, call, code):
    with pytest.raises(TerrainError) as caught:
        call()
    assert caught.value.code == code
    text = str(caught.value)
    assert text.startswith(f"HMPY.{code}: ")
    assert "\n" not in text


def test_empty_support_is_refused():
    geometry = _geometry()
    simulated = N.SimulatedNetwork(
        seepage=np.zeros(N_ROWS * N_COLS, bool),
        network=np.zeros(N_ROWS * N_COLS, bool),
        threshold_m3_s=np.zeros(N_ROWS * N_COLS),
    )
    nowhere = np.zeros(N_ROWS * N_COLS, bool)
    nowhere[0] = True
    with pytest.raises(TerrainError, match=r"HMPY\.E1002: .*holds no cell inside the catchment"):
        N.seepage_distance_cost(
            simulated=simulated,
            observed=nowhere,
            outlet=geometry.outlet,
            catchment=geometry.catchment & ~nowhere,
            metric=geometry.metric,
            distance_to_observed=geometry.distance_to_observed,
            distance_to_observed_raw=geometry.distance_to_observed_raw,
            cell_area_m2=geometry.cell_area_m2,
            length_scale_m=10.0,
            saturation_cap_m=100.0,
        )
