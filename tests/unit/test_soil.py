"""The soil reservoir: laws, kernel, columns and stored product, against the v2 numbers.

The reference numbers of the kernel and of the columns were computed once by the v2 functions
on the inputs drawn below (seeded). The oracle files are read when they exist.
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from hydromodpy.model.soil import (
    LAWS,
    SeasonalKc,
    SoilOptions,
    SoilParameters,
    balance_residual,
    compute_soil,
    full_soil,
    read_soil,
    run_soil_balance,
    seasonal_kc,
    spinup_state,
    write_soil,
)
from hydromodpy.model.soil_columns import (
    aggregate_to_cells,
    capacity_classes,
    catchment_cell_means,
    cell_weights,
    uniform_columns,
)
from hydromodpy.terrain.dem import Raster

ORACLE = Path("/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21/oracle")
KERNELS = ORACLE / "cases/projects/kernels/kernels.npz"
SOIL_E2E = ORACLE / "cases/projects/soil_e2e/soil_replay"
RUN = Path(
    "/home/bb/.cache/hmp-cible-oracle/runs/projects/soil_e2e/basetemp/"
    "test_a_soil_run_replays_from_i0/ws"
)

# -- the four laws ---------------------------------------------------------------------------


@pytest.mark.skipif(not KERNELS.exists(), reason="oracle kernels.npz is missing")
@pytest.mark.parametrize("name", list(LAWS))
def test_a_law_is_the_oracle_kernel(name):
    from hydromodpy.model.etp import oudin

    z = np.load(KERNELS)
    p, temp, lat, days = z["in|p"], z["in|temp"], z["in|lat"], z["in|days"]
    demand = np.clip(oudin(temp, lat, days), 0, None).ravel()
    soil, ru, rows = np.full(1, 50.0), np.full(1, 120.0), []
    for d in range(len(p)):
        out = LAWS[name](soil, np.array([p[d]]), np.array([demand[d]]), ru, 0.5)
        rows.append(np.concatenate([np.ravel(r) for r in out]))
        soil = np.ravel(out[0])  # the oracle carries the first output
    np.testing.assert_allclose(np.array(rows), z[f"soil|{name}"], rtol=1e-12, atol=1e-14)


@pytest.mark.parametrize("name", list(LAWS))
@pytest.mark.parametrize(
    ("soil", "inflow", "demand", "ru"),
    [
        (50.0, 0.0, 3.0, 120.0),  # dry day
        (50.0, 20.0, 3.0, 120.0),  # wet day
        (110.0, 30.0, 2.0, 120.0),  # the store overflows
        (10.0, 0.0, 6.0, 120.0),  # demand above what is left
        (0.0, 4.0, 2.0, 0.0),  # no store
    ],
)
def test_a_law_closes_its_balance(name, soil, inflow, demand, ru):
    args = (np.array([soil]), np.array([inflow]), np.array([demand]), np.array([ru]))
    etr, soil_end, excess = LAWS[name](*args, 0.45)
    assert soil + inflow == pytest.approx(float(etr[0] + soil_end[0] + excess[0]), abs=1e-12)
    assert min(etr[0], soil_end[0], excess[0]) >= -1e-12
    assert soil_end[0] <= ru + 1e-12


# -- the kernel, bit for bit against the v2 --------------------------------------------------

T, N = 420, 6
RNG = np.random.default_rng(7)
P = RNG.gamma(0.5, 7.0, (T, N)) * (RNG.random((T, N)) < 0.5)
SEASON = 2 * np.pi * (np.arange(T)[:, None] - 110) / 365
ETP = np.clip(2.2 + 2.0 * np.sin(SEASON) + RNG.normal(0, 0.3, (T, N)), 0, None)
TEMP = 8 + 9 * np.sin(SEASON) + RNG.normal(0, 2, (T, N))
DAYS = np.arange(np.datetime64("2001-01-01"), np.datetime64("2001-01-01") + np.timedelta64(T, "D"))
RU = np.array([0, 50, 100, 150, 200, 300.0])
SNOW = {"snow_melt_start_c": 0.0, "snow_melt_full_c": 6.0}

# name: (parameters, spin-up, seasonal kc, snow, sums of recharge, runoff, residual ETP, ETR,
# spin-up (cycles, last change))
KERNEL_CASES = {
    "fao56 plain": (
        dict(alpha=0.45, kc=1.0, impervious_fraction=0.0, bypass_fraction=0.0, transit_time_days=0.0),
        True, False, False,
        (956.7243001395318, 0.0, 1895.9644602228918, 3049.7399426775337),
        (2, 8.67522564e-06),
    ),
    "everything on": (
        dict(
            alpha=0.3, kc=1.0, impervious_fraction=np.array([0, 0.05, 0.1, 0.2, 0.0, 0.3]),
            bypass_fraction=0.1, transit_time_days=3.0,
            curve_number=np.array([70, 75, 80, 85, 90, 60.0]), runoff_time_days=2.0,
            runoff_lag_days=1.5, infiltration_ratio=np.array([1, 0.9, 0.8, 0.7, 0.6, 0.5]),
        ),
        True, True, True,
        (962.5511587746652, 696.5862332233855, 1642.8406564430525, 2331.6488234094677),
        (2, 2.39488399e-55),
    ),
    "dingman with curve number": (
        dict(
            alpha=0.45, kc=1.2, impervious_fraction=0.02, bypass_fraction=0.0,
            transit_time_days=0.0, curve_number=75.0, runoff_time_days=0.0, method="dingman",
        ),
        False, False, False,
        (1043.9476450575335, 168.13064979517736, 2757.8285117718306, 3058.3198660390685),
        None,
    ),
    "edijatno_michel routed": (
        dict(
            alpha=0.45, kc=1.0, impervious_fraction=0.0, bypass_fraction=0.05,
            transit_time_days=6.0, method="edijatno_michel",
        ),
        True, False, False,
        (1380.1666209883374, 0.0, 2268.676055890106, 2677.028347010319),
        (3, 0.05074697),
    ),
    "thornthwaite": (
        dict(
            alpha=0.45, kc=1.0, impervious_fraction=0.0, bypass_fraction=0.0,
            transit_time_days=0.0, method="thornthwaite",
        ),
        False, False, False,
        (1179.2556921572743, 0.0, 1684.9667957292565, 3260.7376071711687),
        None,
    ),
}  # fmt: skip


@pytest.mark.parametrize("case", list(KERNEL_CASES))
def test_the_kernel_gives_the_v2_sums(case):
    kwargs, spin, seasonal, snow, sums, spun = KERNEL_CASES[case]
    params = SoilParameters(ru_mm=RU, **kwargs, **(SNOW if snow else {}))
    kc = seasonal_kc(DAYS, 0.6, 1.15, (4, 6, 8, 10)) if seasonal else None
    temp = TEMP if snow else None
    history = None
    initial = full_soil(params)
    if spin:
        year = lambda a: None if a is None else a[:365]  # noqa: E731
        result = spinup_state(
            P[:365], ETP[:365], params, kc_by_day=year(kc), temperature=year(temp)
        )
        assert result.settled
        assert (result.cycles, result.last_change_mm) == pytest.approx(spun, rel=1e-6, abs=1e-50)
        initial, history = result.state, result.last_cycle_runoff_cn
    fluxes = run_soil_balance(
        P, ETP, params, initial, runoff_cn_history_mm=history, kc_by_day=kc, temperature=temp
    )
    got = tuple(
        float(a.sum()) for a in (fluxes.recharge, fluxes.runoff, fluxes.residual_etp, fluxes.etr)
    )
    assert got == pytest.approx(sums, rel=1e-12, abs=1e-12)
    residual = balance_residual(P if not snow else P, fluxes)
    if not snow:
        assert np.abs(residual).max() < 1e-9


def test_the_seasonal_kc_is_a_trapezoid_of_365_days():
    days = np.array(["2001-01-01", "2001-04-01", "2001-06-01", "2001-08-01", "2001-10-01"], "M8[D]")
    kc = seasonal_kc(days, 0.6, 1.15, (4, 6, 8, 10))
    np.testing.assert_allclose(kc, [0.6, 0.6, 1.15, 1.15, 0.6], atol=1e-12)


def test_the_spinup_refuses_nothing_when_it_settles_and_never_full_is_flagged():
    params = SoilParameters(
        ru_mm=np.array([0.0, 1000.0]), alpha=0.45, kc=1.0, impervious_fraction=0.0,
        bypass_fraction=0.0, transit_time_days=0.0,
    )  # fmt: skip
    rain = np.full((365, 2), 0.1)
    result = spinup_state(rain, np.full((365, 2), 0.3), params)
    assert result.never_full.tolist() == [False, True]


# -- the columns -----------------------------------------------------------------------------

GRID_A = (
    np.array([1000.0, 2000.0, 3000.0]),
    np.array([5000.0, 4000.0]),
    (500.0, 3500.0, 3500.0, 5500.0),
)
OUTLINE_A = [(700.0, 3800.0), (2900.0, 3500.0), (3300.0, 5200.0), (900.0, 5400.0)]
TRANSFORM_A = (100.0, 0.0, 500.0, 0.0, -100.0, 5500.0)
# Computed once by the v2 on GeoTIFFs of the rasters below, case "a" (EPSG:2154).
V2_WEIGHTS = [0.14874031007751934, 0.20887166236003443, 0.136697573086082,
              0.14806495184402155, 0.22668545924359873, 0.1309400433887438]  # fmt: skip
V2_RASTER_MEAN = 97.77973106651991
V2_RU_SHAPE_SUM = 60.76627773725851
V2_RU_SHAPE_FIRST = [0.35575151902791696, 0.5409801355472306, 0.6688181124070027]
V2_MAPS = {  # seed, low, high, cell means over the outline
    "curve_number": (2, 55, 90, [71.62548485448805, 73.30034861564636, 68.59047596271222,
                                 74.0606550250137, 73.24007143919495, 72.05675939413217]),
    "impervious": (3, 0.0, 0.4, [0.21798485845733845, 0.18975981110706924, 0.1924315806155881,
                                 0.19250221229403428, 0.17971690181086117, 0.17589626559996618]),
    "infiltration_ratio": (4, 0.2, 1.0, [0.6149431848424977, 0.6327350854873657,
                                         0.6652086193744953, 0.6396334529445883,
                                         0.5908459885709587, 0.5746235899054087]),
}  # fmt: skip
V2_IMPERVIOUS_WITHOUT_OUTLINE = [0.21759282445476857, 0.19958134084939957, 0.20204164121299983,
                                 0.2062684219609946, 0.18020800953730942, 0.17985809853533283]  # fmt: skip


def raster_a() -> Raster:
    rng = np.random.default_rng(1)
    values = rng.gamma(4.0, 25.0, (20, 30)).astype("float32")
    values[rng.random((20, 30)) < 0.03] = -9999
    return Raster(values, TRANSFORM_A, "EPSG:2154", -9999.0)


def map_a(seed: int, low: float, high: float) -> Raster:
    values = np.random.default_rng(seed).uniform(low, high, (20, 30)).astype("float32")
    return Raster(values, TRANSFORM_A, "EPSG:2154", -9999.0)


def outline_a():
    from shapely.geometry import Polygon

    return Polygon(OUTLINE_A)


def test_the_capacity_classes_are_those_of_the_v2():
    x, y, bbox = GRID_A
    weights = cell_weights(x, y, bbox, outline_a())
    np.testing.assert_allclose(weights, V2_WEIGHTS, rtol=1e-14)
    columns = capacity_classes(raster_a(), x, y, "EPSG:2154", bbox, weights)
    assert np.bincount(columns.cell_index).tolist() == [10] * 6
    assert columns.raster_mean_mm == pytest.approx(V2_RASTER_MEAN, rel=1e-13)
    assert columns.ru_shape.sum() == pytest.approx(V2_RU_SHAPE_SUM, rel=1e-13)
    np.testing.assert_allclose(columns.ru_shape[:3], V2_RU_SHAPE_FIRST, rtol=1e-13)
    assert columns.basin_weight.sum() == pytest.approx(1.0, rel=1e-13)
    assert columns.ru_shape @ columns.basin_weight == pytest.approx(1.0, rel=1e-13)
    assert columns.cell_fraction.reshape(6, 10).sum(axis=1) == pytest.approx(np.ones(6))
    assert columns.x[:10].tolist() == [1000.0] * 10  # the first row of cells is the north one


@pytest.mark.parametrize("name", list(V2_MAPS))
def test_the_cell_means_of_a_map_are_those_of_the_v2(name):
    x, y, bbox = GRID_A
    seed, low, high, expected = V2_MAPS[name]
    means = catchment_cell_means(map_a(seed, low, high), name, x, y, "EPSG:2154", bbox, outline_a())
    np.testing.assert_allclose(means, expected, rtol=1e-13)


def test_without_an_outline_every_pixel_of_the_cell_counts():
    x, y, bbox = GRID_A
    means = catchment_cell_means(map_a(3, 0.0, 0.4), "impervious", x, y, "EPSG:2154", bbox, None)
    np.testing.assert_allclose(means, V2_IMPERVIOUS_WITHOUT_OUTLINE, rtol=1e-13)


def test_the_catchment_weights_of_a_cell_are_the_share_of_the_outline():
    from shapely.geometry import box

    x, y = np.array([500.0, 1500.0]), np.array([500.0])
    weights = cell_weights(x, y, (0.0, 0.0, 2000.0, 1000.0), box(0, 0, 1500, 1000))
    np.testing.assert_allclose(weights, [2 / 3, 1 / 3], rtol=1e-15)
    np.testing.assert_allclose(cell_weights(x, y, None, None), [0.5, 0.5])


def test_the_aggregation_sums_the_classes_of_a_cell_by_their_fraction():
    from hydromodpy.model.soil_columns import SoilColumns

    columns = SoilColumns(
        cell_index=np.array([0, 0, 1]), class_index=np.array([0, 1, 0]),
        x=np.zeros(3), y=np.zeros(3), ru_shape=np.ones(3),
        cell_fraction=np.array([0.25, 0.75, 1.0]), basin_weight=np.full(3, 1 / 3),
    )  # fmt: skip
    values = np.array([[4.0, 8.0, 3.0], [0.0, 1.0, 2.0]])
    np.testing.assert_array_equal(aggregate_to_cells(values, columns, 2), [[7.0, 3.0], [0.75, 2.0]])


def test_a_catchment_without_a_capacity_raster_gives_one_column_per_cell():
    x, y, _ = GRID_A
    columns = uniform_columns(x, y, np.full(6, 1 / 6))
    assert columns.cell_index.tolist() == list(range(6))
    assert columns.x.tolist() == [1000.0, 2000.0, 3000.0] * 2
    assert columns.y.tolist() == [5000.0] * 3 + [4000.0] * 3


# -- the product on the oracle inputs --------------------------------------------------------


@pytest.fixture(scope="module")
def soil_run():
    xr = pytest.importorskip("xarray")
    rain, etp = RUN / "data/precipitation/precipitation.nc", RUN / "data/etp/etp.nc"
    if not (rain.exists() and etp.exists() and SOIL_E2E.exists()):
        pytest.skip("the soil_e2e oracle run is missing")
    p, e = xr.open_dataset(rain), xr.open_dataset(etp)
    options = SoilOptions(ru=150.0, transit_time=5.0, spinup="none")
    product = compute_soil(
        p["precipitation"].values, e["etp"].values, options, p["time"].values,
        p["x"].values, p["y"].values, "EPSG:2154", bbox=(0.0, 0.0, 1000.0, 1000.0),
    )  # fmt: skip
    return product, options


def test_the_recharge_of_the_oracle_run_is_bit_equal(soil_run):
    product, _ = soil_run
    z = np.load(SOIL_E2E / "inputs.npz")
    centres = np.load(SOIL_E2E / "mesh.npz")["centers"]
    ix = np.argmin(np.abs(centres[:, 0, None] - product.x[None]), axis=1)
    iy = np.argmin(np.abs(centres[:, 1, None] - product.y[None]), axis=1)
    rate = 1.0e-3 / 86400.0
    kept = None
    for day in range(100):
        key = f"mf6|soil_replay|gwf6|rcha|recharge|{day}"
        kept = z[key] if key in z.files else kept  # a period equal to the last one has no key
        assert np.array_equal(product.recharge[day][iy, ix] * rate, kept), day


def test_the_stored_product_is_the_v4_layout_of_the_v2(soil_run, scratch):
    product, options = soil_run
    write_soil(product, scratch)
    stored = np.load(scratch / "soil.npz")
    assert json.loads((scratch / "soil.json").read_text()) == {
        "spinup_cycles": 0, "never_full_columns": 0, "crs": "EPSG:2154", "raster_mean_mm": None,
    }  # fmt: skip
    assert {"days", "recharge_grid", "fluxes_runoff_quick", "columns_basin_weight", "ru_mm"} <= set(
        stored.files
    )
    assert stored["days"].dtype == np.dtype("datetime64[ns]")
    back = read_soil(scratch, options)
    for name in ("recharge", "residual_etp", "runoff", "days", "precipitation", "etp"):
        assert np.array_equal(getattr(back, name), getattr(product, name))
    assert np.array_equal(back.fluxes.soil_storage, product.fluxes.soil_storage)
    assert back.parameters.ru_mm.tolist() == product.parameters.ru_mm.tolist()
    v2 = sorted((RUN / "projects/soil/.hmp/products").glob("*/*/soil.npz"))
    if v2:
        old = np.load(v2[0])
        assert set(old.files) == set(stored.files)
        assert all(
            np.array_equal(old[n], stored[n]) and old[n].dtype == stored[n].dtype for n in old.files
        )


# -- options ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("given", "field", "expected"),
    [
        ({"ru": "12 cm"}, "ru", 120.0),
        ({"ru": "150 mm"}, "ru", 150.0),
        ({"ru": 90}, "ru", 90.0),
        ({"ru": 1, "transit_time": "1 week"}, "transit_time", 7.0),
        ({"ru": 1, "runoff_lag": "12 hours"}, "runoff_lag", 0.5),
    ],
)
def test_a_text_with_its_unit_reads_in_mm_or_days(given, field, expected):
    assert getattr(SoilOptions(**given), field) == pytest.approx(expected, rel=1e-12)


def test_the_defaults_and_the_tables_of_the_options():
    soil = SoilOptions(ru=150)
    assert (soil.method, soil.alpha, soil.kc, soil.spinup, soil.snow) == (
        "fao56",
        0.45,
        1.0,
        "first_year",
        None,
    )
    assert "alpha" not in soil.model_fields_set
    season = SoilOptions(ru=150, kc={"low": 0.6, "high": 1.15, "months": [4, 6, 8, 10]}).kc
    assert isinstance(season, SeasonalKc)
    assert SoilOptions(ru=150, snow={"enabled": False}).snow is None
    assert SoilOptions(ru=150, snow={"enabled": True}).snow.melt_full == 6.0


def test_the_weights_of_the_catchment_follow_the_pixels_of_the_oracle_maps():
    """The maps of the v2 script, read back as v2 numbers (cell means of a catchment outline)."""
    from shapely.geometry import Polygon

    x, y, bbox = GRID_A
    outline = Polygon([(700, 3300), (3200, 3000), (3300, 5200), (900, 5400)])
    cn = catchment_cell_means(map_a(2, 55, 90), "curve_number", x, y, "EPSG:2154", bbox, None)
    assert cn.shape == (6,)
    assert 55 < cn.min() and cn.max() < 90
    inside = catchment_cell_means(
        map_a(2, 55, 90), "curve_number", x, y, "EPSG:2154", bbox, outline
    )
    assert not np.array_equal(cn, inside)
