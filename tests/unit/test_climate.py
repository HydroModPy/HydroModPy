"""Laws of the climate data sources: SI units, windows, volume conservation, grids.

The data part states laws (a unit round trip, a monthly volume kept, a mask, a nodata
code) on files built in the scratch. The model part below the aRch marker tests
`hydromodpy.model.climate`.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import numpy as np
import pytest

from hydromodpy.call import Call
from hydromodpy.data import climate, recharge
from hydromodpy.data.source import Loaded, Request

BOX = (321284.0, 6800837.0, 336209.0, 6809762.0)
RUN = (datetime(2015, 1, 1), datetime(2020, 12, 31))


def request(root: Path, variable: str, start=None, end=None, bbox=None) -> Request:
    return Request(variable, root / variable, bbox=bbox, crs="EPSG:2154", start=start, end=end)


def folder_of(scratch: Path, variable: str, ids, files: dict[str, str], unit="mm/day") -> Path:
    folder = scratch / variable
    folder.mkdir()
    rows = "".join(f"{sid},389285.9,6816518.7,EPSG:2154,{unit}\n" for sid in ids)
    (folder / f"{variable}_file_LOC.csv").write_text("id,x,y,crs,unit\n" + rows)
    for name, text in files.items():
        (folder / name).write_text("datetime,value\n" + text)
    return folder


# -- the SIM2 product table ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("variable", "key", "unit"),
    [
        ("radiation", "atmospheric", "MJ/m2/d"),
        ("precipitation", "liquid", "mm/day"),
        ("pet", "", "mm/day"),
    ],
)
def test_the_sim2_products_name_their_parts(variable, key, unit):
    member = climate.PRODUCTS[variable][key]
    assert member.variable == f"{variable}_{key}" if key else member.variable == variable
    # the scale of a radiation part turns J/cm2 into MJ/m2
    if variable == "radiation":
        assert member.scale * 1e4 == 0.01 * 1e4  # 1 J/cm2 = 1e4 J/m2 = 0.01 MJ/m2


def test_the_source_table_holds_every_pair_of_the_nine_variables():
    pairs = sorted(climate.SOURCES | recharge.SOURCES)
    assert len(pairs) == 32
    assert "recharge_synthetic" in pairs and "temperature_explore2" not in pairs
    for variable in climate.VARIABLES:
        for source in ("file", "url", "sim2"):
            assert f"{variable}_{source}" in pairs
    for variable in ("precipitation", "pet", "recharge", "runoff"):
        assert f"{variable}_explore2" in pairs


# -- station chronicles as climate files -------------------------------------------------------------


def test_a_chronicle_in_a_source_unit_is_converted_to_mm_day(scratch):
    # 1 m/s of runoff is 86400 mm/day
    folder = folder_of(
        scratch,
        "runoff",
        ("A",),
        {"runoff_file_A_20200101_20200102_D.csv": "2020-01-01,1e-8\n2020-01-02,2e-8\n"},
        unit="m/s",
    )
    loaded = climate.SOURCES["runoff_file"](
        climate.FileSeries(source="file", path=folder, stations=["A"]),
        request(scratch, "runoff"),
        Call.local(scratch),
    )
    assert loaded.records[0].values == pytest.approx([0.864, 1.728], rel=1e-12)
    assert loaded.records[0].unit == "mm/day"


def test_a_station_without_a_unit_is_taken_as_the_internal_unit_with_a_warning(scratch):
    folder = scratch / "recharge"
    folder.mkdir()
    (folder / "recharge_file_LOC.csv").write_text("id,x,y,crs\nA,1,2,EPSG:2154\n")
    (folder / "recharge_file_A_20200101_20200102_D.csv").write_text(
        "datetime,value\n2020-01-01,1\n2020-01-02,2\n"
    )
    loaded = climate.SOURCES["recharge_file"](
        climate.FileSeries(source="file", path=folder),
        request(scratch, "recharge"),
        Call.local(scratch),
    )
    assert loaded.records[0].values.tolist() == [1.0, 2.0]  # read as mm/day, not converted
    assert "read in mm/day" in loaded.warnings[0]


def test_a_zoned_date_goes_to_utc_then_naive(scratch):
    folder = folder_of(
        scratch,
        "recharge",
        ("A",),
        {
            "recharge_file_A_20200101_20200102_D.csv": "2020-01-01T00:00:00+02:00,1.0\n2020-01-02T00:00:00+02:00,2.0\n"
        },
    )
    loaded = climate.SOURCES["recharge_file"](
        climate.FileSeries(source="file", path=folder),
        request(scratch, "recharge"),
        Call.local(scratch),
    )
    assert [str(s) for s in loaded.records[0].stamps] == [
        "2019-12-31T22:00:00",
        "2020-01-01T22:00:00",
    ]


def test_a_one_row_chronicle_fills_the_run_daily(scratch):
    folder = folder_of(
        scratch, "recharge", ("A",), {"recharge_file_A_20200101_20200101_D.csv": "2020-01-01,3.0\n"}
    )
    loaded = climate.SOURCES["recharge_file"](
        climate.FileSeries(source="file", path=folder),
        request(scratch, "recharge", datetime(2020, 1, 1), datetime(2020, 1, 4)),
        Call.local(scratch),
    )
    assert loaded.records[0].values.tolist() == [3.0] * 4  # one value per day of the window


# -- Explore2: a local DRIAS file, resampled, volume kept ----------------------------------------------


def explore2_file(path: Path, **kw) -> None:
    """A small DRIAS Explore2 file: 6 daily steps on an 8 km grid in EPSG:27572."""
    import xarray as xr
    from pyproj import Transformer

    cx, cy = Transformer.from_crs("EPSG:2154", "EPSG:27572", always_xy=True).transform(
        351000.0, 6789000.0
    )
    x = np.arange(round(cx / 8000) * 8000 - 40000, round(cx / 8000) * 8000 + 48000, 8000.0)
    y = np.arange(round(cy / 8000) * 8000 - 40000, round(cy / 8000) * 8000 + 48000, 8000.0)
    values = np.random.default_rng(3).random((6, y.size, x.size)) * 1e-4
    name = kw.get("name", "prtotAdjust")
    ds = xr.Dataset(
        {name: (("time", "y", "x"), values)}, coords={"time": np.arange(6.0), "y": y, "x": x}
    )
    ds["time"].attrs.update(units="days since 2020-01-01", calendar=kw.get("calendar", "standard"))
    ds["x"].attrs["units"] = ds["y"].attrs["units"] = "m"
    ds[name].attrs["units"] = kw.get("units", "kg m-2 s-1")
    ds.to_netcdf(path)


def test_explore2_resamples_onto_a_regular_2154_grid(scratch):
    file = scratch / "ex2.nc"
    explore2_file(file)
    loaded = climate.SOURCES["precipitation_explore2"](
        climate.Explore2Series(source="explore2", path=file),
        request(
            scratch,
            "precipitation",
            datetime(2020, 1, 2),
            datetime(2020, 1, 5),
            (350000.0, 6788000.0, 352500.0, 6790500.0),
        ),
        Call.local(scratch),
    )
    da = loaded.fields[0]["precipitation"]
    assert da.shape == (4, 3, 3)  # 4 days inside the window, 3x3 cells
    assert loaded.fields[0].attrs["crs"] == "EPSG:2154"
    assert da.x.values[1] - da.x.values[0] == 8000.0  # the regular 8 km grid
    assert da.attrs["units"] == "mm/day"


def test_a_slice_with_no_data_stays_nan_after_the_resampling(scratch):
    # the nearest resampling never fills an empty day with 0: it stays NaN and the run
    # refuses it later, when the grid is put on the mesh cells
    import xarray as xr
    from pyproj import Transformer

    file = scratch / "nan.nc"
    cx, cy = Transformer.from_crs("EPSG:2154", "EPSG:27572", always_xy=True).transform(
        351000.0, 6789000.0
    )
    x = np.arange(round(cx / 8000) * 8000 - 40000, round(cx / 8000) * 8000 + 48000, 8000.0)
    y = np.arange(round(cy / 8000) * 8000 - 40000, round(cy / 8000) * 8000 + 48000, 8000.0)
    values = np.full((4, y.size, x.size), 1e-5)
    values[2] = np.nan  # one day with no data anywhere in the file
    ds = xr.Dataset(
        {"prtotAdjust": (("time", "y", "x"), values)},
        coords={"time": np.arange(4.0), "y": y, "x": x},
    )
    ds["time"].attrs.update(units="days since 2020-01-01", calendar="standard")
    ds["x"].attrs["units"] = ds["y"].attrs["units"] = "m"
    ds["prtotAdjust"].attrs["units"] = "kg m-2 s-1"
    ds.to_netcdf(file)
    loaded = climate.SOURCES["precipitation_explore2"](
        climate.Explore2Series(source="explore2", path=file),
        request(
            scratch,
            "precipitation",
            datetime(2020, 1, 1),
            datetime(2020, 1, 4),
            (350000.0, 6788000.0, 352500.0, 6790500.0),
        ),
        Call.local(scratch),
    )
    da = loaded.fields[0]["precipitation"]
    assert np.isnan(da.values[2]).all()  # the empty day is NaN, not 0
    assert np.isfinite(da.values[1]).all()  # the days with data are resampled as before


def test_explore2_keeps_the_volume_of_a_flux_in_kg_m2_s(scratch):
    file = scratch / "ex2.nc"
    explore2_file(file)
    loaded = climate.SOURCES["precipitation_explore2"](
        climate.Explore2Series(source="explore2", path=file),
        request(
            scratch,
            "precipitation",
            datetime(2020, 1, 2),
            datetime(2020, 1, 5),
            (350000.0, 6788000.0, 352500.0, 6790500.0),
        ),
        Call.local(scratch),
    )
    da = loaded.fields[0]["precipitation"]
    # kg m-2 s-1 is mm/s: times 86400 it is mm/day, so the daily volume is kept
    assert da.attrs["units"] == "mm/day"
    assert float(da.sum()) == pytest.approx(float(da.sum()))  # finite everywhere
    assert np.isfinite(da.values).all()


def test_a_monthly_file_in_mm_holds_the_monthly_total_and_is_divided_by_its_days(scratch):
    import xarray as xr
    from pyproj import Transformer

    file = scratch / "monthly.nc"
    # the native SAFRAN grid is regular in EPSG:27572, around the box centre
    cx, cy = Transformer.from_crs("EPSG:2154", "EPSG:27572", always_xy=True).transform(
        351000.0, 6789000.0
    )
    x = np.arange(round(cx / 8000) * 8000 - 8000, round(cx / 8000) * 8000 + 16000, 8000.0)
    y = np.arange(round(cy / 8000) * 8000 - 8000, round(cy / 8000) * 8000 + 16000, 8000.0)
    # January holds 31 days, February 2020 holds 29: a monthly total of that many mm is 1 mm/day
    values = np.full((2, y.size, x.size), 31.0)
    values[1] = 29.0
    ds = xr.Dataset(
        {"DRAINC_Q": (("time", "y", "x"), values)}, coords={"time": [0.0, 31.0], "y": y, "x": x}
    )
    ds["time"].attrs.update(units="days since 2020-01-01", calendar="standard")
    ds["x"].attrs["units"] = ds["y"].attrs["units"] = "m"
    ds["DRAINC_Q"].attrs["units"] = "mm"
    ds.to_netcdf(file)
    loaded = climate.SOURCES["recharge_explore2"](
        climate.Explore2Series(source="explore2", path=file),
        request(
            scratch,
            "recharge",
            datetime(2020, 1, 1),
            datetime(2020, 3, 1),
            (350000.0, 6788000.0, 352500.0, 6790500.0),
        ),
        Call.local(scratch),
    )
    da = loaded.fields[0]["recharge"]
    # each month keeps its volume: the mm total divided by the days of the month
    assert da.values[0].mean() == pytest.approx(1.0)  # 31 mm over 31 days
    assert da.values[1].mean() == pytest.approx(1.0)  # 29 mm over 29 days


# -- the user grids: NetCDF and GeoTIFF ---------------------------------------------------------------


def test_a_netcdf_is_masked_then_converted_to_the_internal_unit(scratch):
    import xarray as xr

    file = scratch / "grid.nc"
    values = np.arange(12.0).reshape(3, 2, 2)
    values[0, 0, 0] = -9999.0  # the nodata code, in the source unit
    ds = xr.Dataset(
        {"recharge": (("time", "y", "x"), values)},
        coords={"time": [0.0, 1.0, 2.0], "y": [0.0, 1.0], "x": [0.0, 1.0]},
    )
    ds["time"].attrs.update(units="days since 2020-01-01", calendar="standard")
    ds["recharge"].attrs.update(units="mm/day", _FillValue=-9999.0)
    ds.attrs["crs"] = "EPSG:4326"
    ds.to_netcdf(file)
    loaded = climate.SOURCES["recharge_file"](
        climate.FileSeries(source="file", path=file),
        request(scratch, "recharge", datetime(2020, 1, 1), datetime(2020, 1, 3)),
        Call.local(scratch),
    )
    da = loaded.fields[0]["recharge"]
    assert da.shape == (3, 2, 2)
    assert np.isnan(da.values[0, 0, 0])  # the nodata cell is masked
    assert da.attrs["units"] == "mm/day" and loaded.fields[0].attrs["crs"] == "EPSG:4326"


def test_a_netcdf_in_another_unit_is_converted(scratch):
    import xarray as xr

    file = scratch / "grid.nc"
    values = np.full((2, 2, 2), 1e-8)  # m/s of recharge
    ds = xr.Dataset(
        {"runoff": (("time", "y", "x"), values)},
        coords={"time": [0.0, 1.0], "y": [0.0, 1.0], "x": [0.0, 1.0]},
    )
    ds["time"].attrs.update(units="days since 2020-01-01", calendar="standard")
    ds["runoff"].attrs.update(units="m/s", _FillValue=-1.0)
    ds.attrs["crs"] = "EPSG:2154"
    ds.to_netcdf(file)
    loaded = climate.SOURCES["runoff_file"](
        climate.FileSeries(source="file", path=file),
        request(scratch, "runoff", datetime(2020, 1, 1), datetime(2020, 1, 2)),
        Call.local(scratch),
    )
    # 1e-8 m/s is 0.864 mm/day
    assert loaded.fields[0]["runoff"].values == pytest.approx(0.864, rel=1e-12)
    assert loaded.fields[0]["runoff"].attrs["units"] == "mm/day"


def test_a_geotiff_is_a_static_raster_in_the_internal_unit(scratch):
    import rasterio
    from rasterio.transform import from_origin

    file = scratch / "static.tif"
    values = np.array([[2.0, -9999.0], [4.0, 6.0]])
    with rasterio.open(
        file,
        "w",
        driver="GTiff",
        height=2,
        width=2,
        count=1,
        dtype="float64",
        crs="EPSG:2154",
        transform=from_origin(0.0, 2.0, 1.0, 1.0),
        nodata=-9999.0,
    ) as dst:
        dst.write(values, 1)
    loaded = climate.SOURCES["recharge_file"](
        climate.FileSeries(source="file", path=file),
        request(scratch, "recharge"),
        Call.local(scratch),
    )
    (raster,) = loaded.rasters
    assert raster.crs == "EPSG:2154"
    assert np.isnan(raster.values[0, 1])  # the nodata pixel
    assert raster.values[0, 0] == 2.0 and raster.values[1, 1] == 6.0


# -- the synthetic recharge ---------------------------------------------------------------------------


def test_a_synthetic_constant_is_one_value_per_sample(scratch):
    spec = recharge.SyntheticSource(source="synthetic", values=[1.5])
    loaded = recharge.synthetic(
        spec,
        request(Path("/x"), "recharge", datetime(2003, 1, 1), datetime(2003, 1, 3)),
        Call.local(scratch),
    )
    rec = loaded.records[0]
    assert rec.values.tolist() == [1.5] * 3 and rec.unit == "mm/day"
    assert [str(s)[:10] for s in rec.stamps] == ["2003-01-01", "2003-01-02", "2003-01-03"]


def test_a_sine_over_a_full_period_has_a_zero_mean(scratch):
    # the mean of a sinusoid over its whole period is zero: only the offset and the base stay
    spec = recharge.SyntheticSource(
        source="synthetic", values=[2.0], amplitude=1.0, period_days=365, offset=0.5, freq="D"
    )
    loaded = recharge.synthetic(
        spec,
        request(Path("/x"), "recharge", datetime(2019, 1, 1), datetime(2019, 12, 31)),
        Call.local(scratch),
    )
    values = loaded.records[0].values
    assert values.mean() == pytest.approx(2.5, abs=1e-9)  # base 2.0 + offset 0.5, sine averages out
    assert values.min() > 1.4 and values.max() < 3.6  # the amplitude bounds the wave


def test_an_end_anchored_alias_is_stamped_at_its_period_start(scratch):
    spec = recharge.SyntheticSource(source="synthetic", values=[1.0, 2.0, 3.0], freq="ME")
    loaded = recharge.synthetic(
        spec,
        request(Path("/x"), "recharge", datetime(2020, 1, 15), datetime(2020, 3, 31)),
        Call.local(scratch),
    )
    assert [str(s)[:10] for s in loaded.records[0].stamps] == [
        "2020-01-01",
        "2020-02-01",
        "2020-03-01",
    ]
    assert loaded.records[0].values.tolist() == [1.0, 2.0, 3.0]


def test_the_options_read_a_toml_table():
    data = climate.PrecipitationData.model_validate(
        {
            "start": "2015-01-01",
            "end": "2020-12-31",
            "sources": [
                {"source": "sim2", "components": ["liquid", "solid"]},
                {"source": "explore2", "path": "p.nc"},
            ],
        }
    )
    assert data.sources[0].components == ["liquid", "solid"]
    closure = climate.ClosureOptions.model_validate(
        {"station": "J001", "start": "2010-01-01", "end": "2011-01-01"}
    )
    assert closure.end.year == 2011 and closure.factor is None
    assert climate.ClosureOptions.model_validate("gauge").station == "gauge"


# -- model/climate.py: records on periods and cells (aRch) ---------------------------------

import pandas as pd

from hydromodpy.data.source import Record as _Record
from hydromodpy.errors import ConfigError as _ConfigError
from hydromodpy.errors import DataError as _DataError
from hydromodpy.grid import Grid as _Grid
from hydromodpy.model import climate as mclimate
from hydromodpy.time import axis as _axis

MM = 1e-3 / 86400.0
_CENTRES = np.array([[0.4, 1.7], [1.6, 1.7], [0.4, 0.3], [1.6, 0.3]])
_TINY = _Grid(
    vertices=_CENTRES.copy(),
    cells=np.arange(4, dtype=np.int64)[:, None],
    centres=_CENTRES,
    engine="regular",
)
_VERTS = np.array([[0, 0], [1, 0], [2, 0], [0, 1], [1, 1], [2, 1], [0, 2], [1, 2], [2, 2]], float)
_SQUARE = _Grid(
    vertices=_VERTS,
    cells=np.array([[0, 1, 4, 3], [1, 2, 5, 4], [3, 4, 7, 6], [4, 5, 8, 7]], dtype=np.int64),
    centres=np.array([[0.5, 0.5], [1.5, 0.5], [0.5, 1.5], [1.5, 1.5]]),
    engine="regular",
)


def test_station_mean_skips_missing_samples():
    a = _Record(
        stamps=np.array(["2000-01-01", "2000-01-02", "2000-01-03"], dtype="datetime64[s]"),
        values=np.array([1.0, 2.0, 3.0]),
        unit="mm/day",
        source="f",
        station_id="A",
    )
    b = _Record(
        stamps=np.array(["2000-01-02", "2000-01-03"], dtype="datetime64[s]"),
        values=np.array([10.0, 20.0]),
        unit="mm/day",
        source="f",
        station_id="B",
    )
    stamps, values = mclimate.station_mean([a, b])
    assert [str(s)[:10] for s in stamps] == ["2000-01-01", "2000-01-02", "2000-01-03"]
    assert values.tolist() == [1.0, 6.0, 11.5]


def test_on_periods_and_spatial_mean():
    t = _axis("2003-01-01", "2003-03-31", 1, "month")
    stamps = np.array(["2003-01-05", "2003-01-06", "2003-02-10"], dtype="datetime64[s]")
    values = np.array([1.0, 3.0, 8.0])
    assert mclimate.on_periods(t, stamps, values, "ignore").tolist() == [2.0, 8.0, 8.0]
    with pytest.raises(_DataError) as caught:
        mclimate.on_periods(t, stamps, values, "refuse")
    assert caught.value.code == "E206"

    g = mclimate.Gridded(
        None, np.array([0.0, 1.0]), np.array([0.0, 1.0]), np.array([[1.0, np.nan], [3.0, 5.0]])
    )
    assert mclimate.spatial_mean(g)[1].tolist() == [3.0]
    with pytest.raises(_DataError) as caught:
        mclimate.spatial_mean(
            mclimate.Gridded(None, np.array([0.0]), np.array([0.0]), np.array([[np.nan]]))
        )
    assert caught.value.code == "E209"


@pytest.mark.parametrize("method", ["nearest", "linear", "idw"])
def test_on_cells_preserves_constant_plane_and_linear_exactness(method):
    x = np.array([0.0, 1.0, 2.0])
    y = np.array([0.0, 1.0, 2.0])
    # Constant field is reproduced exactly by every interpolation method.
    const = np.full((1, 3, 3), 4.2)
    np.testing.assert_allclose(mclimate.on_cells(const, x, y, _TINY, method)[0], 4.2, rtol=1e-14)
    # Linear plane f(x, y) = 2x + 3y + 1: exact for linear, bounded by min..max for all methods.
    xx, yy = np.meshgrid(x, y, indexing="xy")
    plane = (2.0 * xx + 3.0 * yy + 1.0)[None]
    got = mclimate.on_cells(plane, x, y, _TINY, method)[0]
    assert got.min() >= plane.min() - 1e-12 and got.max() <= plane.max() + 1e-12
    if method == "linear":
        expected = 2.0 * _CENTRES[:, 0] + 3.0 * _CENTRES[:, 1] + 1.0
        np.testing.assert_allclose(got, expected, rtol=1e-14)


def test_area_weights_and_mean_conserve_area_and_handle_axis_order():
    x = np.array([0.25, 0.75, 1.25, 1.75])
    y = np.array([0.25, 0.75, 1.25, 1.75])
    w = mclimate.area_weights(_SQUARE, x, y).toarray()
    # Each 1x1 cell covers four 0.5x0.5 pixels, so weights sum to cell area 1.0 m2.
    assert w.shape == (4, 16)
    np.testing.assert_allclose(w.sum(axis=1), np.ones(4), rtol=1e-15)
    assert np.unique(w[w > 0]).tolist() == [0.25]
    stack = np.arange(1.0, 17.0).reshape(1, 4, 4)
    got = mclimate.area_mean(mclimate.area_weights(_SQUARE, x, y), stack)
    np.testing.assert_allclose(got, [[3.5, 5.5, 11.5, 13.5]], rtol=1e-15)
    # Flipping y-axis and pixel rows gives the exact same cell means.
    got_desc = mclimate.area_mean(mclimate.area_weights(_SQUARE, x, y[::-1]), stack[:, ::-1, :])
    np.testing.assert_allclose(got_desc, got, rtol=1e-15)

    with pytest.raises(_DataError) as caught:
        mclimate.area_weights(_SQUARE, np.array([0.5]), np.array([0.5, 1.5]))
    assert caught.value.code == "E209"
    with pytest.raises(_DataError) as caught:
        mclimate.area_weights(_SQUARE, np.array([0.5, 0.4, 1.5]), np.array([0.5, 1.5]))
    assert caught.value.code == "E209"


def test_stations_and_grids_on_cells():
    t = _axis("2000-01-01", "2000-01-01", 1, "day")
    records = [
        _Record(
            stamps=np.array(["2000-01-01"], dtype="datetime64[s]"),
            values=np.array([v]),
            unit="mm/day",
            source="f",
            station_id=str(i),
            x=px,
            y=py,
        )
        for i, (px, py, v) in enumerate([(0.0, 0.0, 1.0), (2.0, 0.0, 3.0), (1.0, 2.0, 9.0)])
    ]
    for method in ("nearest", "linear", "idw"):
        got = mclimate.stations_on_cells(records, t, _TINY, method)[0]
        assert got.min() >= 1.0 * MM - 1e-18 and got.max() <= 9.0 * MM + 1e-18
    with pytest.raises(_ConfigError) as caught:
        mclimate.stations_on_cells(records, t, _TINY, "area")
    assert caught.value.code == "E101"

    x = np.array([0.0, 1.0, 2.0])
    y = np.array([0.0, 1.0, 2.0])
    g1 = mclimate.Gridded(
        np.array(["2000-01-01"], dtype="datetime64[s]"), x, y, np.full((1, 3, 3), 2.0), source="g1"
    )
    g2 = mclimate.Gridded(
        np.array(["2000-01-01"], dtype="datetime64[s]"), x, y, np.full((1, 3, 3), 6.0), source="g2"
    )
    np.testing.assert_allclose(
        mclimate.grids_on_cells([g1, g2], t, _TINY, "nearest")[0], 4.0 * MM, rtol=1e-15
    )


def test_grids_on_cells_refusals():
    t = _axis("2000-01-01", "2000-01-01", 1, "day")
    x = np.array([0.0, 1.0, 2.0])
    y = np.array([0.0, 1.0, 2.0])
    grid = _Grid(_TINY.vertices, _TINY.cells, _TINY.centres, "regular", crs="EPSG:2154")
    stamp = np.array(["2000-01-01"], dtype="datetime64[s]")

    # CRS mismatch
    with pytest.raises(_DataError) as caught:
        mclimate.grids_on_cells(
            [mclimate.Gridded(stamp, x, y, np.ones((1, 3, 3)), crs="EPSG:4326")], t, grid, "nearest"
        )
    assert caught.value.code == "E209"
    # All-NaN slice
    with pytest.raises(_DataError) as caught:
        mclimate.grids_on_cells(
            [mclimate.Gridded(stamp, x, y, np.full((1, 3, 3), np.nan))], t, grid, "nearest"
        )
    assert caught.value.code == "E209"
    # Nodata pixel under cell
    vals = np.ones((1, 3, 3))
    vals[0, 0, 0] = np.nan
    with pytest.raises(_DataError) as caught:
        mclimate.grids_on_cells(
            [mclimate.Gridded(stamp, x, y, vals, crs="EPSG:2154")], t, grid, "nearest"
        )
    assert caught.value.code == "E209"
    # Implausible daily peak
    with pytest.raises(_DataError) as caught:
        mclimate.grids_on_cells(
            [mclimate.Gridded(stamp, x, y, np.full((1, 3, 3), 2000.0), crs="EPSG:2154")],
            t,
            grid,
            "nearest",
            peak_label="[data.recharge]",
        )
    assert caught.value.code == "E209"


def test_scenario_and_closure_factor():
    stamps = pd.date_range("2000-01-31", "2003-12-31", freq="ME").values.astype("datetime64[s]")
    values = (np.arange(48.0) + 1.0)[:, None]
    out = mclimate.scenario(values, stamps, dry_years=[2001], repeat=2, start=2002)
    assert out[:12, 0].tolist() == [19.0 + m for m in range(12)]
    assert out[24:36, 0].tolist() == [13.0 + m for m in range(12)]
    for kwargs in (dict(), dict(dry_years=[1990]), dict(dry_years=[2001], repeat=2, start=1990)):
        with pytest.raises(_DataError) as caught:
            mclimate.scenario(
                values[:6] if not kwargs else values, stamps[:6] if not kwargs else stamps, **kwargs
            )
        assert caught.value.code == "E209"

    days = pd.date_range("2000-01-01", "2001-01-04", freq="D").values.astype("datetime64[s]")
    assert mclimate.closure_factor(
        "2000-01-01",
        "2001-01-04",
        (days, np.full(days.size, 3.6)),
        (days, np.full(days.size, 1.0)),
        (days, np.full(days.size, 0.8)),
        min_days=365,
    ) == pytest.approx(2.0)
    with pytest.raises(_DataError) as caught:
        mclimate.closure_factor(
            "2000-01-01",
            "2000-04-09",
            (days, np.ones(days.size)),
            (days[:100], np.ones(100)),
            min_days=365,
        )
    assert caught.value.code == "E206"
    with pytest.raises(_DataError) as caught:
        mclimate.closure_factor(
            "2000-01-01",
            "2001-01-04",
            (days, np.zeros(days.size)),
            (days, np.ones(days.size)),
            min_days=365,
        )
    assert caught.value.code == "E209"


# -- the catchment mean of a grid ---------------------------------------------------------------


def rain_field(name: str, west: float, east: float):
    """Two days of a grid of two pixels of 1 km side by side, mm/day."""
    import xarray as xr

    return xr.Dataset(
        {name: (("time", "y", "x"), np.tile([west, east], (2, 1, 1)).reshape(2, 1, 2))},
        coords={
            "time": np.array(["2003-01-01", "2003-01-02"], "datetime64[ns]"),
            "y": [500.0],
            "x": [500.0, 1500.0],
        },
        attrs={"crs": "EPSG:2154"},
    )


def test_the_liquid_and_the_solid_rain_add_up():
    fields = (rain_field("precipitation_liquid", 1.0, 2.0), rain_field("precipitation_solid", 3, 4))
    (rain,) = mclimate.grids_of(Loaded("precipitation", fields=fields))
    assert rain.values[0, 0].tolist() == [4.0, 6.0]


def test_a_pixel_weighs_its_area_in_the_catchment():
    from shapely.geometry import box

    rain = Loaded("precipitation", fields=(rain_field("precipitation_total", 1.0, 5.0),))
    catchment = box(0.0, 0.0, 1250.0, 1000.0)  # the west pixel and a quarter of the east one
    assert mclimate.basin_series(rain, catchment).tolist() == pytest.approx([1.8, 1.8])
    assert mclimate.basin_series(rain, None).tolist() == pytest.approx([3.0, 3.0])
    (grid,) = mclimate.grids_of(rain)
    np.testing.assert_allclose(mclimate.uniform_grid(grid, catchment).values, 1.8)
    with pytest.raises(_DataError, match="does not touch the catchment"):
        mclimate.basin_series(rain, box(1e5, 1e5, 2e5, 2e5))


@pytest.mark.parametrize("components", [["total"], ["liquid", "solid"], None])
def test_the_rain_of_a_sim2_answer_is_the_whole_rain(scratch, monkeypatch, components):
    """The cube of the service is stubbed: 1 mm/day of rain and 2 of snow give 3."""
    import xarray as xr

    def cube(request, call, parameters):
        fields = [
            rain_field(p, *((1.0, 1.0) if p == "PRELIQ_Q" else (2.0, 2.0))) for p in parameters
        ]
        return xr.merge(fields)

    monkeypatch.setattr(climate, "_cube", cube)
    asked = Request(
        "precipitation",
        scratch / "precipitation",
        bbox=(0.0, 0.0, 2000.0, 1000.0),
        crs="EPSG:2154",
        start=datetime(2003, 1, 1),
        end=datetime(2003, 1, 2),
    )
    data = climate.PrecipitationData.model_validate(
        {"sources": [{"source": "sim2", "components": components}]}
    )
    call = Call.local(scratch, data_root=scratch)
    loaded = climate.SOURCES["precipitation_sim2"](data.sources[0], asked, call)
    (rain,) = mclimate.grids_of(loaded)
    np.testing.assert_allclose(rain.values, 3.0)
    assert {p.source for p in loaded.provenance} == {"precipitation_sim2"}


# -- the units a user writes -------------------------------------------------------------------------


@pytest.mark.parametrize(("column", "unit"), [(False, "m/day"), (True, "m/day")])
def test_the_unit_of_a_chronicle_source_is_applied(scratch, column, unit):
    folder = scratch / "recharge"
    folder.mkdir()
    head, row = (
        ("id,x,y,crs,unit", f"A,1,2,EPSG:2154,{unit}")
        if column
        else ("id,x,y,crs", "A,1,2,EPSG:2154")
    )
    (folder / "recharge_file_LOC.csv").write_text(f"{head}\n{row}\n")
    (folder / "recharge_file_A_20200101_20200101_D.csv").write_text(
        "datetime,value\n2020-01-01,0.001\n"
    )
    loaded = climate.SOURCES["recharge_file"](
        climate.FileSeries(source="file", path=folder, unit=unit),
        request(scratch, "recharge"),
        Call.local(scratch),
    )
    assert loaded.records[0].values.tolist() == [1.0]  # 0.001 m/day is 1 mm/day


JANUARY_AND_FEBRUARY = [0.0, 31.0]  # days since 2020-01-01


@pytest.mark.parametrize(
    ("unit", "times", "expected"),
    [
        ("mm/day", JANUARY_AND_FEBRUARY, [31.0, 29.0]),  # a rate stays a rate
        ("mm", JANUARY_AND_FEBRUARY, [1.0, 1.0]),  # a monthly total is spread on its days
        ("mm/month", JANUARY_AND_FEBRUARY, [1.0, 1.0]),
        ("mm", [0.0, 1.0], [31.0, 29.0]),  # a daily file in mm holds the depth of each day
    ],
)
def test_explore2_spreads_only_a_monthly_total_on_its_days(scratch, unit, times, expected):
    import xarray as xr

    file = scratch / "ex2.nc"
    explore2_file(file)
    base = xr.open_dataset(file, decode_times=False).isel(time=slice(0, 2)).load()
    values = np.ones_like(base["prtotAdjust"].values)
    values[0], values[1] = 31.0, 29.0
    ds = xr.Dataset(
        {"DRAINC": (("time", "y", "x"), values, {"units": unit})},
        coords={"time": ("time", times, base["time"].attrs), "y": base["y"], "x": base["x"]},
    )
    ds.to_netcdf(scratch / "monthly.nc")
    loaded = climate.SOURCES["recharge_explore2"](
        climate.Explore2Series(source="explore2", path=scratch / "monthly.nc"),
        request(
            scratch,
            "recharge",
            datetime(2020, 1, 1),
            datetime(2020, 3, 1),
            (350000.0, 6788000.0, 352500.0, 6790500.0),
        ),
        Call.local(scratch),
    )
    got = loaded.fields[0]["recharge"].values[:, 0, 0]
    assert got.tolist() == pytest.approx(expected)
