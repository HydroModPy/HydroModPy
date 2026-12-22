"""End-to-end Model assembly invariants and per-lake discharge chronicle binding."""

from __future__ import annotations

import dataclasses
from pathlib import Path

import geopandas
import numpy as np
import pandas
import pytest
from shapely.geometry import box

from hydromodpy.data.source import Loaded, Record
from hydromodpy.errors import ConfigError, DataError, SolverError
from hydromodpy.grid import Grid
from hydromodpy.model import ModelOptions, build
from hydromodpy.model.boundaries import Drain, FixedHead
from hydromodpy.model.column import Column, modflow_column
from hydromodpy.model.initial import HeadRule
from hydromodpy.model.lakes import LakeOptions, lake_records
from hydromodpy.model.model import lake_series_of
from hydromodpy.terrain.dem import Raster, Site
from hydromodpy.time import TimeAxis, undated
from tests.unit.test_lake_cells import column_of, quads


def _row_grid() -> Grid:
    """Three 10 m x 10 m cells in a single west-to-east row."""
    vertices = np.array(
        [
            (0.0, 10.0),
            (10.0, 10.0),
            (20.0, 10.0),
            (30.0, 10.0),
            (0.0, 0.0),
            (10.0, 0.0),
            (20.0, 0.0),
            (30.0, 0.0),
        ]
    )
    cells = np.array([[0, 1, 5, 4], [1, 2, 6, 5], [2, 3, 7, 6]], dtype=np.int64)
    return Grid(
        vertices=vertices,
        cells=cells,
        centres=vertices[cells].mean(axis=1),
        engine="regular",
        shape=(1, 3),
        crs="EPSG:2154",
    )


def _row_column(grid: Grid) -> Column:
    n = grid.n_cells
    return Column(
        ground=np.full(n, 10.0),
        top=np.full(n, 10.0),
        botm=np.stack([np.full(n, 5.0), np.full(n, 0.0)]),
        idomain=np.ones((2, n), dtype=np.int32),
    )


def _three_period_time(steady=(True, False, False)) -> TimeAxis:
    t0 = np.datetime64("2003-01-01T00:00:00", "s")
    return TimeAxis(
        start=t0,
        ends=np.array(
            [
                t0 + np.timedelta64(31, "D"),
                t0 + np.timedelta64(59, "D"),
                t0 + np.timedelta64(90, "D"),
            ],
            dtype="datetime64[s]",
        ),
        steady=np.asarray(steady, dtype=bool),
        nstp=np.ones(3, dtype=np.int64),
        tsmult=np.ones(3),
    )


def _lake_inflow_loaded(station_id: str, value: float = 2.0) -> Loaded:
    t0 = np.datetime64("2003-01-01T00:00:00", "s")
    stamps = t0 + np.arange(90).astype("timedelta64[D]")
    return Loaded(
        "lake_inflow",
        records=(
            Record(
                stamps=stamps.astype("datetime64[s]"),
                values=np.full(90, value),
                unit="m3/s",
                source="file",
                station_id=station_id,
            ),
        ),
    )


def test_build_assembles_consistent_frozen_model():
    """Building from typed sections yields SI read-only arrays, positive K, and valid column."""
    grid = _row_grid()
    dem = np.array([[12.0, 11.0, 10.0]])
    site = Site(
        dem=dem,
        xmin=0.0,
        ymax=10.0,
        dx=10.0,
        dy=10.0,
        crs="EPSG:2154",
        nodata=-9999.0,
        outline=None,
    )
    options = ModelOptions(
        thickness=20.0,
        layers={"n": 2},
        K="1e-4 m/s",
        boundaries={"west": {"value": 9.5}},
        drain=True,
        recharge={"value": 1.0, "unit": "mm/day"},
    )
    time = _three_period_time()
    model = build(options, time, grid, site, modflow_column)

    assert model.thickness == 20.0
    assert model.K.shape == (2, 3) and np.all(model.K == 1e-4)
    assert model.Sy.shape == (2, 3) and np.all(model.Sy == 0.05)  # transient default
    assert model.Ss.shape == (2, 3) and np.all(model.Ss == 1e-5)  # transient default
    assert not model.K.flags.writeable and not model.recharge.flags.writeable
    np.testing.assert_allclose(model.column.thickness.sum(axis=0), 20.0)
    np.testing.assert_allclose(model.recharge, 1.0e-3 / 86400.0)
    assert isinstance(model.initial, HeadRule) and model.initial.kind == "top"
    assert any(isinstance(b, FixedHead) and b.name == "west" for b in model.boundaries)
    assert any(isinstance(b, Drain) for b in model.boundaries)


def test_build_refuses_a_transient_flow_without_specific_yield():
    """A nodata pixel of the Sy map leaves Sy = 0 on an active cell of a transient flow."""
    grid = _row_grid()
    site = Site(
        dem=np.array([[10.0, 10.0, 10.0]]),
        xmin=0.0,
        ymax=10.0,
        dx=10.0,
        dy=10.0,
        crs="EPSG:2154",
        nodata=-9999.0,
        outline=None,
    )
    options = ModelOptions(K="1e-4 m/s", Sy={"map": "sy"})
    sy = Raster(
        values=np.array([[0.1, -9999.0, 0.1]]),
        transform=(10.0, 0.0, 0.0, 0.0, -10.0, 10.0),
        crs="EPSG:2154",
        nodata=-9999.0,
        name="sy",
    )
    loaded = {"maps": Loaded("maps", files=(Path("carte_Sy_2024.tif"),), rasters=(sy,))}
    with pytest.raises(SolverError) as excinfo:
        build(options, _three_period_time(), grid, site, modflow_column, loaded=loaded)
    assert excinfo.value.code == "E405"


def test_build_without_params_leaves_k_none():
    grid = _row_grid()
    site = Site(
        dem=np.array([[10.0, 10.0, 10.0]]),
        xmin=0.0,
        ymax=10.0,
        dx=10.0,
        dy=10.0,
        crs="EPSG:2154",
        nodata=-9999.0,
        outline=None,
    )
    model = build(ModelOptions(), _three_period_time(), grid, site, modflow_column)
    assert model.K is None and model.K33 is None and model.params == {}


def test_loaded_lake_inflow_binds_to_lake_forcing():
    """Loaded per-lake discharge chronicle feeds lake inflow in m3/s, zeroed on steady periods."""
    grid = _row_grid()
    column = _row_column(grid)
    time = _three_period_time()
    lake = LakeOptions(bed_leakance=1e-6, initial_stage=9.0)
    loaded = {"lake_inflow": _lake_inflow_loaded("r")}
    series = lake_series_of(loaded, time, {"r": lake}, "refuse")
    assert series == {"r": {"inflow": [2.0, 2.0, 2.0]}}
    abacus = {"r": {"stage": [8.0, 10.0], "volume": [0.0, 200.0], "sarea": [50.0, 100.0]}}
    records = lake_records(
        {"r": lake},
        grid,
        column,
        {"r": [1]},
        abacus,
        time=time,
        folder=Path("."),
        series_values=series,
    )
    np.testing.assert_array_equal(records[0].forcings["inflow"], [0.0, 2.0, 2.0])


def test_unknown_lake_chronicle_is_refused():
    lake = LakeOptions(bed_leakance=1e-6, initial_stage=9.0)
    loaded = {"lake_withdrawal": _lake_inflow_loaded("nope")}
    with pytest.raises(ConfigError) as excinfo:
        lake_series_of(loaded, _three_period_time(), {"r": lake}, "refuse")
    assert excinfo.value.code == "E101"


def _square(n: int = 6) -> tuple[Grid, Site]:
    """`n` x `n` cells of 10 m, west to east then north to south, on flat ground at 5 m."""
    grid = quads(n, n, 10.0, 10.0)
    site = Site(
        dem=np.full((n, n), 5.0),
        xmin=0.0,
        ymax=10.0 * n,
        dx=10.0,
        dy=10.0,
        crs=grid.crs,
        nodata=-9999.0,
        outline=None,
        outlet=(30.0, 0.0),
    )
    return grid, site


def _reservoir(grid: Grid) -> dict[str, Loaded]:
    """A lake over `box(2, 17, 58, 58)` and its abacus, for the lake `lac`."""
    geometry = geopandas.GeoDataFrame(geometry=[box(2, 17, 58, 58)], crs=grid.crs)
    abacus = pandas.DataFrame(
        {"lake_id": "lac", "stage": [0, 10], "volume": [0, 1e4], "sarea": [1000, 2000]}
    )
    return {
        "lake_geometry": Loaded("lake_geometry", features=geometry),
        "lake_abacus": Loaded("lake_abacus", features=abacus),
    }


@pytest.mark.parametrize("spillway", [False, True])
def test_a_cutoff_wall_drops_the_lake_cells_and_the_spillway_behind_it(spillway):
    grid, site = _square()
    lake = {
        "bed_leakance": 1e-6,
        "initial_stage": 4.0,
        # the reservoir lies on the north of the wall, its footprint crosses it
        "cutoff_wall": {"line": [[0, 17], [60, 17]], "depth": 14, "leakance": 1e-8},
    }
    if spillway:
        weir = {"type": "weir", "crest": 4, "width": 2, "mover": {"downstream_reach": True}}
        lake["outlets"] = [weir]
    options = ModelOptions(K="1e-4 m/s", lakes={"lac": lake})

    def build_it():
        return build(
            options, undated(), grid, site, lambda *_: column_of(grid), loaded=_reservoir(grid)
        )

    if spillway:
        # no network here, so the refusal names the dam foot: the cell under the wall
        with pytest.raises(ConfigError, match=r"dam foot \(cell 26\)"):
            build_it()
        return
    model = build_it()
    assert np.flatnonzero(model.column.idomain[0] <= 0).tolist() == list(range(24))


@pytest.mark.parametrize("policy", ["refuse", "warn"])
def test_a_lake_record_that_stops_early_follows_outside_record(policy):
    lake = LakeOptions(bed_leakance=1e-6, initial_stage=9.0)
    record = _lake_inflow_loaded("r").records[0]
    short = dataclasses.replace(record, stamps=record.stamps[:10], values=record.values[:10])
    loaded = {"lake_inflow": Loaded("lake_inflow", records=(short,))}
    if policy == "refuse":
        with pytest.raises(DataError) as excinfo:
            lake_series_of(loaded, _three_period_time(), {"r": lake}, policy)
        assert excinfo.value.code == "E206" and "lake_inflow" in str(excinfo.value)
        return
    with pytest.warns(UserWarning, match="lake_inflow"):
        series = lake_series_of(loaded, _three_period_time(), {"r": lake}, policy)
    assert series == {"r": {"inflow": [2.0, 2.0, 2.0]}}


def test_a_blank_day_of_a_lake_record_is_dropped():
    lake = LakeOptions(bed_leakance=1e-6, initial_stage=9.0)
    record = _lake_inflow_loaded("r").records[0]
    values = record.values.copy()
    values[40] = np.nan
    loaded = {
        "lake_inflow": Loaded("lake_inflow", records=(dataclasses.replace(record, values=values),))
    }
    series = lake_series_of(loaded, _three_period_time(), {"r": lake}, "refuse")
    assert series == {"r": {"inflow": [2.0, 2.0, 2.0]}}


def test_a_drain_sits_under_a_pinched_top_layer():
    grid = _row_grid()
    column = _row_column(grid)
    idomain = column.idomain.copy()
    idomain[0, 1] = -1
    column = dataclasses.replace(column, idomain=idomain)
    site = Site(
        dem=np.full((1, 3), 10.0),
        xmin=0.0,
        ymax=10.0,
        dx=10.0,
        dy=10.0,
        crs=grid.crs,
        nodata=-9999.0,
        outline=None,
    )
    options = ModelOptions(K="1e-4 m/s", drain=True)
    model = build(options, _three_period_time(), grid, site, lambda *_: column)
    (drain,) = model.boundaries
    assert drain.layers.tolist() == [0, 1, 0]
    np.testing.assert_allclose(drain.conductance, 1e-4 * 100.0 / 1.0)


def test_a_mover_to_a_reach_is_refused_without_a_stream_network():
    grid, site = _square()
    lake = {
        "bed_leakance": 1e-6,
        "initial_stage": 4.0,
        "outlets": [{"type": "weir", "crest": 4, "width": 2, "mover": {"reach": 1}}],
    }
    options = ModelOptions(K="1e-4 m/s", lakes={"lac": lake})
    with pytest.raises(ConfigError, match="names no reach"):
        build(options, undated(), grid, site, lambda *_: column_of(grid), loaded=_reservoir(grid))
