"""Physical laws, analytical checks, property tests and storage round-trip of the soil reservoir."""

from __future__ import annotations

import json

import numpy as np
import pytest
import xarray as xr
from hypothesis import given, settings
from hypothesis import strategies as st

from hydromodpy.data.source import Loaded
from hydromodpy.errors import DataError
from hydromodpy.model.soil import (
    SoilParameters,
    compute_soil,
    full_soil,
    run_soil_balance,
    seasonal_kc,
    snow_step,
    spinup_state,
    weather_grids,
)
from hydromodpy.model.soil_columns import (
    SoilColumns,
    aggregate_to_cells,
    capacity_classes,
    catchment_cell_means,
    cell_weights,
    uniform_columns,
)
from hydromodpy.model.soil_laws import (
    LAWS,
    apply_runoff_lag,
    curve_number_runoff,
    retention_mm,
    route_linear_reservoir,
    transit_in_history,
)
from hydromodpy.model.soil_options import SeasonalKc, SoilOptions
from hydromodpy.terrain.dem import Raster

# -- storage laws: conservation, bounds and monotonicity ------------------------------------


def balance_residual(precipitation: np.ndarray, fluxes) -> np.ndarray:
    """Daily mass-balance residual ``P - ETR - R - Q - sum(dS)`` in mm/day (near machine epsilon)."""

    def delta(stored: np.ndarray, start: np.ndarray) -> np.ndarray:
        return stored - np.concatenate([start[np.newaxis, :], stored[:-1]], axis=0)

    return (
        precipitation
        - fluxes.etr
        - fluxes.recharge
        - fluxes.runoff
        - delta(fluxes.soil_storage, fluxes.soil_storage_start)
        - delta(fluxes.transit_storage, fluxes.transit_storage_start)
        - delta(fluxes.cn_storage, fluxes.cn_storage_start)
        - delta(fluxes.lag_storage, fluxes.lag_storage_start)
        - delta(fluxes.snow_storage, fluxes.snow_storage_start)
    )


@pytest.mark.parametrize("name", list(LAWS))
@pytest.mark.parametrize(
    ("soil", "inflow", "demand", "ru"),
    [
        (50.0, 0.0, 3.0, 120.0),
        (50.0, 20.0, 3.0, 120.0),
        (110.0, 30.0, 2.0, 120.0),
        (10.0, 0.0, 6.0, 120.0),
        (0.0, 4.0, 2.0, 0.0),
    ],
)
def test_every_law_closes_mass_and_respects_bounds(name, soil, inflow, demand, ru):
    etr, soil_end, excess = LAWS[name](
        np.array([soil]), np.array([inflow]), np.array([demand]), np.array([ru]), 0.45
    )
    assert soil + inflow == pytest.approx(float(etr[0] + soil_end[0] + excess[0]), abs=1e-12)
    assert min(etr[0], soil_end[0], excess[0]) >= -1e-12
    assert soil_end[0] <= ru + 1e-12


@pytest.mark.parametrize("name", list(LAWS))
def test_larger_ru_reduces_or_keeps_excess(name):
    low = LAWS[name](np.array([50.0]), np.array([80.0]), np.array([2.0]), np.array([60.0]), 0.45)[2]
    high = LAWS[name](np.array([50.0]), np.array([80.0]), np.array([2.0]), np.array([200.0]), 0.45)[
        2
    ]
    assert high[0] <= low[0] + 1e-12


# -- property tests (hypothesis) ------------------------------------------------------------


@settings(max_examples=40, deadline=None)
@given(
    method=st.sampled_from(list(LAWS)),
    ru=st.one_of(st.just(0.0), st.floats(min_value=1.0, max_value=400.0)),
    precip=st.lists(st.floats(min_value=0.0, max_value=80.0), min_size=5, max_size=40),
    etp=st.lists(st.floats(min_value=0.0, max_value=15.0), min_size=5, max_size=40),
    impervious=st.floats(min_value=0.0, max_value=0.6),
    bypass=st.floats(min_value=0.0, max_value=0.4),
    infil=st.floats(min_value=0.2, max_value=1.0),
    transit=st.floats(min_value=0.0, max_value=10.0),
    cn=st.one_of(st.none(), st.floats(min_value=45.0, max_value=92.0)),
    lag=st.floats(min_value=0.0, max_value=3.0),
)
def test_soil_balance_closes_for_any_positive_forcing_and_ru(
    method, ru, precip, etp, impervious, bypass, infil, transit, cn, lag
):
    n = min(len(precip), len(etp))
    p = np.asarray(precip[:n], dtype=float)[:, None]
    e = np.asarray(etp[:n], dtype=float)[:, None]
    params = SoilParameters(
        ru_mm=np.array([ru]),
        alpha=0.45,
        kc=1.0,
        impervious_fraction=impervious,
        bypass_fraction=bypass,
        transit_time_days=transit,
        curve_number=cn,
        runoff_time_days=1.5 if cn is not None else 0.0,
        runoff_lag_days=lag if cn is not None else 0.0,
        infiltration_ratio=infil,
        method=method,
    )
    fluxes = run_soil_balance(p, e, params, full_soil(params))
    assert np.max(np.abs(balance_residual(p, fluxes))) < 1e-9


@settings(max_examples=40, deadline=None)
@given(
    method=st.sampled_from(list(LAWS)),
    precip=st.lists(st.floats(min_value=0.0, max_value=80.0), min_size=5, max_size=40),
    etp=st.lists(st.floats(min_value=0.0, max_value=15.0), min_size=5, max_size=40),
)
def test_zero_ru_passes_p_minus_etp_straight_through(method, precip, etp):
    n = min(len(precip), len(etp))
    p = np.asarray(precip[:n], dtype=float)[:, None]
    e = np.asarray(etp[:n], dtype=float)[:, None]
    params = SoilParameters(
        ru_mm=np.array([0.0]),
        alpha=0.45,
        kc=1.0,
        impervious_fraction=0.0,
        bypass_fraction=0.0,
        transit_time_days=0.0,
        method=method,
    )
    fluxes = run_soil_balance(p, e, params, full_soil(params))
    np.testing.assert_allclose(fluxes.recharge, np.maximum(p - e, 0.0), atol=1e-12)
    np.testing.assert_allclose(fluxes.etr, np.minimum(p, e), atol=1e-12)


# -- snow, curve number, routing, lag, seasonal kc and spinup -------------------------------


def test_snow_step_conserves_mass_and_respects_melt_bounds():
    params = SoilParameters(
        ru_mm=np.array([100.0]),
        alpha=0.45,
        kc=1.0,
        impervious_fraction=0.0,
        bypass_fraction=0.0,
        transit_time_days=0.0,
        snow_melt_start_c=0.0,
        snow_melt_full_c=6.0,
    )
    # Below melt_start: everything accumulates as snow.
    liq, pack = snow_step(np.array([10.0]), np.array([5.0]), np.array([-2.0]), params)
    assert liq[0] == 0.0 and pack[0] == 15.0
    # Above melt_full: entire pack + precipitation leaves as liquid.
    liq, pack = snow_step(np.array([15.0]), np.array([4.0]), np.array([8.0]), params)
    assert liq[0] == 19.0 and pack[0] == 0.0
    # Mid-range: mass closes exactly.
    liq, pack = snow_step(np.array([10.0]), np.array([6.0]), np.array([3.0]), params)
    assert liq[0] + (pack[0] - 10.0) == pytest.approx(6.0, abs=1e-12)


def test_curve_number_threshold_and_monotonicity():
    s_dry = retention_mm(75.0, np.array([0.0]))
    s_wet = retention_mm(75.0, np.array([1.0]))
    assert s_wet[0] < s_dry[0]
    assert curve_number_runoff(np.array([0.19 * s_dry[0]]), s_dry, 0.2)[0] == 0.0
    q_dry = curve_number_runoff(np.array([60.0]), s_dry, 0.2)[0]
    q_wet = curve_number_runoff(np.array([60.0]), s_wet, 0.2)[0]
    assert 0.0 < q_dry < q_wet < 60.0
    # less rain kept before the runoff starts makes more of it, and none kept gives P^2 / (P + S)
    assert curve_number_runoff(np.array([60.0]), s_dry, 0.05)[0] > q_dry
    assert curve_number_runoff(np.array([60.0]), np.array([60.0]), 0.0)[0] == 30.0


def test_linear_reservoir_and_fractional_runoff_lag_conserve_mass():
    out, store = route_linear_reservoir(np.array([10.0]), np.array([4.0]), 3.0)
    assert out[0] + (store[0] - 4.0) == pytest.approx(10.0, abs=1e-12)

    series = np.array([[0.0], [10.0], [0.0], [0.0], [0.0]])
    lagged = apply_runoff_lag(series, 1.5)
    np.testing.assert_allclose(lagged[:, 0], [0.0, 0.0, 5.0, 5.0, 0.0], atol=1e-12)
    assert lagged.sum() == pytest.approx(series.sum(), abs=1e-12)


def test_transit_in_history_is_the_runoff_of_the_last_lag_days():
    # Constant 10 mm/day history: a lag of L days holds exactly 10 * L mm in transit.
    assert transit_in_history(np.full((30, 1), 10.0), 2.0)[0] == pytest.approx(20.0, abs=1e-9)
    assert transit_in_history(np.full((30, 1), 10.0), 2.5)[0] == pytest.approx(25.0, abs=1e-9)


def test_lag_store_opens_with_the_water_in_transit_in_the_history():
    # A 2-day lag after a constant 10 mm/day spin-up history leaves 20 mm in transit at day 0;
    # with no rain afterwards the store drains over two days and never goes negative.
    params = SoilParameters(
        ru_mm=np.array([100.0]),
        alpha=0.45,
        kc=1.0,
        impervious_fraction=0.0,
        bypass_fraction=0.0,
        transit_time_days=0.0,
        curve_number=90.0,
        runoff_time_days=0.0,
        runoff_lag_days=2.0,
    )
    n = 6
    p = np.zeros((n, 1))
    e = np.zeros((n, 1))
    fluxes = run_soil_balance(
        p, e, params, full_soil(params), runoff_cn_history_mm=np.full((30, 1), 10.0)
    )
    assert fluxes.lag_storage_start[0] == pytest.approx(20.0, abs=1e-9)
    np.testing.assert_allclose(fluxes.runoff_cn[:, 0], [10.0, 10.0, 0.0, 0.0, 0.0, 0.0], atol=1e-12)
    np.testing.assert_allclose(
        fluxes.lag_storage[:, 0], [10.0, 0.0, 0.0, 0.0, 0.0, 0.0], atol=1e-12
    )
    assert np.max(np.abs(balance_residual(p, fluxes))) < 1e-9


@settings(max_examples=30, deadline=None)
@given(
    lag=st.floats(min_value=0.5, max_value=4.0),
    hist=st.lists(st.floats(min_value=0.0, max_value=60.0), min_size=20, max_size=40),
    precip=st.lists(st.floats(min_value=0.0, max_value=60.0), min_size=10, max_size=20),
    etp=st.lists(st.floats(min_value=0.0, max_value=15.0), min_size=10, max_size=20),
)
def test_lag_store_with_history_never_negative_and_budget_closes(lag, hist, precip, etp):
    n = min(len(precip), len(etp))
    p = np.asarray(precip[:n], dtype=float)[:, None]
    e = np.asarray(etp[:n], dtype=float)[:, None]
    params = SoilParameters(
        ru_mm=np.array([120.0]),
        alpha=0.45,
        kc=1.0,
        impervious_fraction=0.0,
        bypass_fraction=0.0,
        transit_time_days=2.0,
        curve_number=90.0,
        runoff_time_days=1.0,
        runoff_lag_days=lag,
    )
    history = np.asarray(hist, dtype=float)[:, None]
    fluxes = run_soil_balance(p, e, params, full_soil(params), runoff_cn_history_mm=history)
    assert fluxes.lag_storage_start[0] >= -1e-9
    assert fluxes.lag_storage.min() >= -1e-9
    assert np.max(np.abs(balance_residual(p, fluxes))) < 1e-9


def test_seasonal_kc_hits_trapezoid_anchors_including_winter_wrap():
    days = np.array(["2001-01-01", "2001-04-01", "2001-06-01", "2001-08-01", "2001-10-01"], "M8[D]")
    np.testing.assert_allclose(
        seasonal_kc(days, 0.6, 1.15, (4, 6, 8, 10)), [0.6, 0.6, 1.15, 1.15, 0.6], atol=1e-12
    )
    winter_days = np.array(["2001-10-01", "2001-03-01", "2001-06-01", "2001-07-01"], "M8[D]")
    np.testing.assert_allclose(
        seasonal_kc(winter_days, 0.4, 1.1, (10, 3, 6, 7)), [0.4, 1.1, 1.1, 0.4], atol=1e-12
    )


def test_spinup_settles_and_flags_never_full_column():
    params = SoilParameters(
        ru_mm=np.array([0.0, 1000.0]),
        alpha=0.45,
        kc=1.0,
        impervious_fraction=0.0,
        bypass_fraction=0.0,
        transit_time_days=0.0,
    )
    arid = spinup_state(np.full((365, 2), 0.1), np.full((365, 2), 0.3), params)
    assert arid.never_full.tolist() == [False, True]

    # A seasonal cycle with wet winter refills the store and settles within a few cycles.
    t = np.arange(365)[:, None]
    rain = np.where(t < 150, 4.0, 0.5)
    etp = np.where(t < 150, 1.0, 3.0)
    seasonal_params = SoilParameters(
        ru_mm=np.array([150.0]),
        alpha=0.45,
        kc=1.0,
        impervious_fraction=0.0,
        bypass_fraction=0.0,
        transit_time_days=3.0,
    )
    spun = spinup_state(rain, etp, seasonal_params)
    assert spun.settled.all() and not spun.never_full[0]


# -- soil columns and maps ------------------------------------------------------------------

GRID_A = (
    np.array([1000.0, 2000.0, 3000.0]),
    np.array([5000.0, 4000.0]),
    (500.0, 3500.0, 3500.0, 5500.0),
)
TRANSFORM_A = (100.0, 0.0, 500.0, 0.0, -100.0, 5500.0)


def test_cell_weights_equal_catchment_area_share():
    from shapely.geometry import box

    x, y = np.array([500.0, 1500.0]), np.array([500.0])
    weights = cell_weights(x, y, box(0, 0, 1500, 1000))
    np.testing.assert_allclose(weights, [2 / 3, 1 / 3], rtol=1e-15)
    np.testing.assert_allclose(cell_weights(x, y, None), [0.5, 0.5])


def test_capacity_classes_preserve_basin_mean_and_cell_fractions():
    from shapely.geometry import Polygon

    x, y, bbox = GRID_A
    outline = Polygon([(700, 3800), (2900, 3500), (3300, 5200), (900, 5400)])
    rng = np.random.default_rng(1)
    vals = rng.gamma(4.0, 25.0, (20, 30)).astype("float32")
    vals[rng.random((20, 30)) < 0.03] = -9999.0
    raster = Raster(vals, TRANSFORM_A, "EPSG:2154", -9999.0)

    weights = cell_weights(x, y, outline)
    columns = capacity_classes(raster, x, y, "EPSG:2154", bbox, weights, outline)
    assert np.bincount(columns.cell_index).tolist() == [10] * 6
    assert columns.basin_weight.sum() == pytest.approx(1.0, rel=1e-13)
    assert columns.ru_shape @ columns.basin_weight == pytest.approx(1.0, rel=1e-13)
    assert columns.cell_fraction.reshape(6, 10).sum(axis=1) == pytest.approx(np.ones(6))


def _halves(west, east):
    """An 80 by 80 raster of 100 m pixels over two 4 km cells, one capacity per cell half."""
    vals = np.full((80, 80), east, dtype="float32")
    vals[:, :20] = west
    return Raster(vals, (100.0, 0.0, 0.0, 0.0, -100.0, 8000.0), "EPSG:2154", -9999.0)


def test_capacity_classes_read_only_the_pixels_of_the_catchment():
    from shapely.geometry import box

    x, y, bbox = np.array([2000.0, 6000.0]), np.array([4000.0]), (0.0, 0.0, 8000.0, 8000.0)
    outline = box(500, 3000, 1500, 5000)  # on the 80 mm soils of the first cell only
    weights = cell_weights(x, y, outline)
    columns = capacity_classes(_halves(80.0, 200.0), x, y, "EPSG:2154", bbox, weights, outline)
    assert columns.raster_mean_mm == pytest.approx(80.0)
    # the second cell, out of the catchment, takes the soils of the catchment
    np.testing.assert_allclose(columns.ru_shape, 1.0)
    assert set(columns.cell_index) == {0, 1}

    whole = capacity_classes(_halves(80.0, 200.0), x, y, "EPSG:2154", bbox, weights, None)
    assert whole.raster_mean_mm == pytest.approx(140.0)


@pytest.mark.parametrize(
    ("west", "east", "fragment"),
    [
        (-9999.0, 200.0, "no valid pixel inside the catchment"),
        (-9999.0, -9999.0, "no valid pixel in forcing cell"),
        (-5.0, 200.0, "negative values"),
    ],
)
def test_capacity_classes_refuse_a_raster_that_misses_the_catchment(west, east, fragment):
    from shapely.geometry import box

    x, y, bbox = np.array([2000.0, 6000.0]), np.array([4000.0]), (0.0, 0.0, 8000.0, 8000.0)
    outline = box(500, 3000, 1500, 5000)
    with pytest.raises(DataError, match=fragment):
        capacity_classes(
            _halves(west, east), x, y, "EPSG:2154", bbox, cell_weights(x, y, outline), outline
        )


def test_catchment_cell_means_respects_outline_and_bounds():
    from shapely.geometry import Polygon

    x, y, bbox = GRID_A
    vals = np.random.default_rng(2).uniform(55.0, 90.0, (20, 30)).astype("float32")
    raster = Raster(vals, TRANSFORM_A, "EPSG:2154", -9999.0)
    outline = Polygon([(700, 3300), (3200, 3000), (3300, 5200), (900, 5400)])
    full = catchment_cell_means(raster, "curve_number", x, y, "EPSG:2154", bbox, None)
    masked = catchment_cell_means(raster, "curve_number", x, y, "EPSG:2154", bbox, outline)
    assert full.shape == (6,) and masked.shape == (6,)
    assert 55.0 < full.min() and full.max() < 90.0
    assert not np.array_equal(full, masked)


def test_aggregate_to_cells_and_uniform_columns():
    cols = SoilColumns(
        cell_index=np.array([0, 0, 1]),
        class_index=np.array([0, 1, 0]),
        x=np.zeros(3),
        y=np.zeros(3),
        ru_shape=np.ones(3),
        cell_fraction=np.array([0.25, 0.75, 1.0]),
        basin_weight=np.full(3, 1 / 3),
    )
    values = np.array([[4.0, 8.0, 3.0], [0.0, 1.0, 2.0]])
    np.testing.assert_array_equal(aggregate_to_cells(values, cols, 2), [[7.0, 3.0], [0.75, 2.0]])

    x, y, _ = GRID_A
    uni = uniform_columns(x, y, np.full(6, 1 / 6))
    assert uni.cell_index.tolist() == list(range(6))
    assert uni.x.tolist() == [1000.0, 2000.0, 3000.0] * 2


# -- product I/O and options ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("given", "field", "expected"),
    [
        ({"capacity": "12 cm"}, "capacity_mm", 120.0),
        ({"capacity": "150 mm"}, "capacity_mm", 150.0),
        ({"capacity": {"map": "ru", "mean": "90 mm"}}, "capacity_mm", 90.0),
        ({"capacity": 0}, "capacity_mm", 0.0),
        ({"capacity": "1 mm", "transit_time": "1 week"}, "transit_time", 7.0),
        ({"capacity": "1 mm", "runoff_lag": "12 hours"}, "runoff_lag", 0.5),
    ],
)
def test_options_unit_strings_and_defaults(given, field, expected):
    assert getattr(SoilOptions(**given), field) == pytest.approx(expected, rel=1e-12)


def test_options_defaults_and_short_forms():
    soil = SoilOptions.model_validate("150 mm")
    assert soil.capacity.value == 150.0
    assert (soil.method, soil.alpha, soil.kc, soil.spinup, soil.snow) == (
        "fao56",
        0.45,
        1.0,
        "first_year",
        None,
    )
    seasonal = {"low": 0.6, "high": 1.15, "months": [4, 6, 8, 10]}
    assert isinstance(SoilOptions(capacity="150 mm", kc=seasonal).kc, SeasonalKc)
    assert SoilOptions(capacity="150 mm", snow=False).snow is None
    assert SoilOptions(capacity="150 mm", snow=True).snow.melt_full == 6.0


# -- the weather grids of the balance ---------------------------------------------------------

RUN_DAYS = np.arange(np.datetime64("2001-01-01"), np.datetime64("2001-01-11"))


def weather(name, first="2001-01-01", y=(4000.0, 0.0), crs="EPSG:2154", variable=None, days=10):
    """One daily grid of 2 x 1 pixels of 4 km, as a source gives it."""
    stamps = np.datetime64(first) + np.arange(days)
    values = np.arange(days * 2, dtype=float).reshape(days, 2, 1)
    dataset = xr.Dataset(
        {variable or name: (("time", "y", "x"), values)},
        coords={"time": stamps.astype("datetime64[ns]"), "y": list(y), "x": [0.0]},
        attrs={"crs": crs},
    )
    return Loaded(name, fields=(dataset,))


def test_the_balance_reads_the_run_days_of_a_longer_grid_named_by_its_product():
    rain = weather("precipitation", "2000-12-30", variable="precipitation_total", days=20)
    found, etp, temperature = weather_grids(
        {"precipitation": rain, "pet": weather("pet")}, RUN_DAYS, "EPSG:2154"
    )
    assert temperature is None
    assert found.values[0, :, 0].tolist() == [4.0, 5.0]  # the third day of the file
    assert etp.values.shape == found.values.shape == (10, 2, 1)


@pytest.mark.parametrize(
    ("etp", "fragment"),
    [
        (weather("pet", "1975-01-01"), "misses 10 days"),
        (weather("pet", y=(0.0, 4000.0)), "differ along y"),
        (weather("pet", crs="EPSG:4326"), "EPSG:4326"),
        (Loaded("pet", fields=weather("pet").fields * 2), "keep one source"),
        (Loaded("pet"), "needs a"),
    ],
)
def test_the_balance_refuses_a_grid_it_cannot_pair(etp, fragment):
    loaded = {"precipitation": weather("precipitation"), "pet": etp}
    with pytest.raises(DataError, match=fragment):
        weather_grids(loaded, RUN_DAYS, "EPSG:2154")
