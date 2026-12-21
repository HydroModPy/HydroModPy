"""End-to-end Model assembly invariants and per-lake discharge chronicle binding."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from hydromodpy.data.source import Loaded, Record
from hydromodpy.errors import ConfigError, SolverError
from hydromodpy.grid import Grid
from hydromodpy.model import build
from hydromodpy.model.boundaries import Drain, DrainRule, FixedHead
from hydromodpy.model.column import Column, ConstantThickness, DomainOptions, modflow_column
from hydromodpy.model.flow import FlowOptions
from hydromodpy.model.initial import HeadRule
from hydromodpy.model.lakes import LakeOptions, lake_records
from hydromodpy.model.model import lake_series_of
from hydromodpy.terrain.dem import Raster, Site
from hydromodpy.time import TimeAxis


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
    domain = DomainOptions(
        depth_model=ConstantThickness(thickness=20.0),
        layers={"genmtd_lay": "constant", "nlay": 2},
    )
    flow = FlowOptions.model_validate(
        {
            "flow_regime": "transient",
            "param": {"K": {"field": {"kind": "homogeneous", "value": "1e-4 m/s"}}},
            "bc": {
                "west_side": {"id": "west_side", "enabled": True, "value": 9.5},
                "drainage": {"id": "drainage", "enabled": True},
            },
            "sinks_sources": {
                "recharge": {"enabled": True, "values": 1.0, "units": "mm/day"},
            },
        }
    )
    time = _three_period_time()
    model = build(flow, domain, time, grid, site, modflow_column, DrainRule())

    assert model.thickness == 20.0
    assert model.K.shape == (2, 3) and np.all(model.K == 1e-4)
    assert model.Sy.shape == (2, 3) and np.all(model.Sy == 0.05)  # transient default
    assert model.Ss.shape == (2, 3) and np.all(model.Ss == 1e-5)  # transient default
    assert not model.K.flags.writeable and not model.recharge.flags.writeable
    np.testing.assert_allclose(model.column.thickness.sum(axis=0), 20.0)
    np.testing.assert_allclose(model.recharge, 1.0e-3 / 86400.0)
    assert isinstance(model.initial, HeadRule) and model.initial.kind == "top"
    assert any(isinstance(b, FixedHead) and b.name == "west_side" for b in model.boundaries)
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
    flow = FlowOptions.model_validate(
        {
            "flow_regime": "transient",
            "param": {
                "K": {"field": {"kind": "homogeneous", "value": "1e-4 m/s"}},
                "Sy": {"field": {"kind": "raster", "map": "sy"}},
            },
        }
    )
    sy = Raster(
        values=np.array([[0.1, -9999.0, 0.1]]),
        transform=(10.0, 0.0, 0.0, 0.0, -10.0, 10.0),
        crs="EPSG:2154",
        nodata=-9999.0,
    )
    loaded = {"property_map": Loaded("property_map", files=(Path("sy.tif"),), rasters=(sy,))}
    with pytest.raises(SolverError) as excinfo:
        build(
            flow, DomainOptions(), _three_period_time(), grid, site, modflow_column, loaded=loaded
        )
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
    model = build(FlowOptions(), DomainOptions(), _three_period_time(), grid, site, modflow_column)
    assert model.K is None and model.K33 is None and model.params == {}


def test_loaded_lake_inflow_binds_to_lake_forcing():
    """Loaded per-lake discharge chronicle feeds lake inflow in m3/s, zeroed on steady periods."""
    grid = _row_grid()
    column = _row_column(grid)
    time = _three_period_time()
    lake = LakeOptions.model_validate({"enabled": True, "bedleak": 1e-6, "initial_stage": 9.0})
    loaded = {"lake_inflow": _lake_inflow_loaded("r")}
    series = lake_series_of(loaded, time, {"r": lake})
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
    lake = LakeOptions.model_validate({"enabled": True, "bedleak": 1e-6, "initial_stage": 9.0})
    loaded = {"lake_withdrawal": _lake_inflow_loaded("nope")}
    with pytest.raises(ConfigError) as excinfo:
        lake_series_of(loaded, _three_period_time(), {"r": lake})
    assert excinfo.value.code == "E101"
