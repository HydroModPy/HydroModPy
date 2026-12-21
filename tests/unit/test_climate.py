"""Climate sources against the values of the v2 on the same files.

SIM2 files are replayed from the cache of the v2 examples with a Call that allows no host,
so a miss would be refused. The expected numbers were computed once with the v2 Python
(`hydromodpy.data.ingest.custom_points`, `custom_grids`, `explore2_files`, `synthetic`).
"""

from __future__ import annotations

import shutil
from datetime import datetime
from pathlib import Path

import numpy as np
import pytest

from hydromodpy.call import Call
from hydromodpy.data import climate, recharge
from hydromodpy.data.source import Request

EXAMPLES = Path("/home/bb/.cache/hmp-frozen/74654eb1d/examples/data")
pytestmark = pytest.mark.skipif(not EXAMPLES.is_dir(), reason="the v2 examples are not here")
BOX = (321284.0, 6800837.0, 336209.0, 6809762.0)
RUN = (datetime(2015, 1, 1), datetime(2020, 12, 31))


def spec(cls, **keys):
    return cls(**keys)


def request(root: Path, variable: str, start=None, end=None, bbox=None) -> Request:
    return Request(variable, root / variable, bbox=bbox, crs="EPSG:2154", start=start, end=end)


@pytest.mark.parametrize(
    ("variable", "stem", "name", "total"),
    [
        ("etp", "etp_sim2_2a58bb92_20150101_20201231", "etp", 50557.3984375),
        (
            "precipitation",
            "precipitation_total_sim2_2a58bb92_20150101_20201231",
            "precipitation_total",
            56448.203125,
        ),
        ("recharge", "recharge_sim2_2a58bb92_20150101_20201231", "recharge", 14617.1005859375),
        ("runoff", "runoff_sim2_2a58bb92_20150101_20201231", "runoff", 5134.599609375),
    ],
)
def test_a_cached_sim2_grid_is_read_without_a_host(scratch, variable, stem, name, total):
    folder = scratch / "data" / variable
    folder.mkdir(parents=True)
    for suffix in (".nc", ".nc.json"):
        shutil.copy(EXAMPLES / variable / f"{stem}{suffix}", folder / f"{stem}{suffix}")
    call = Call.bounded(scratch, hosts=(), data_root=scratch / "data")
    fn = climate.SOURCES[f"{variable}_sim2"]
    loaded = fn(
        climate.Sim2Series(source="sim2"),
        request(scratch / "data", variable, *RUN, bbox=BOX),
        call,
    )
    (ds,) = loaded.fields
    assert ds[name].shape == (2192, 3, 4)
    assert float(ds[name].sum()) == total


@pytest.mark.parametrize(
    ("variable", "key", "unit"),
    [("radiation", "atmospheric", "MJ/m2/d"), ("precipitation", "liquid", "mm/day")],
)
def test_the_sim2_products_name_their_parts(variable, key, unit):
    member = climate.PRODUCTS[variable][key]
    assert member.variable == f"{variable}_{key}"
    assert member.scale == (0.01 if variable == "radiation" else 1.0)


def test_the_source_table_holds_every_pair_of_the_v2():
    pairs = sorted(climate.SOURCES | recharge.SOURCES)
    assert len(pairs) == 32
    assert "recharge_synthetic" in pairs and "temperature_explore2" not in pairs


# Explore2: the file is made here, the numbers come from the v2 reader on the same file.
def explore2_file(path: Path, **kw) -> None:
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
        {name: (("time", "y", "x"), values)},
        coords={"time": np.arange(6.0), "y": y, "x": x},
    )
    ds["time"].attrs.update(units="days since 2020-01-01", calendar=kw.get("calendar", "standard"))
    ds["x"].attrs["units"] = ds["y"].attrs["units"] = "m"
    ds[name].attrs["units"] = kw.get("units", "kg m-2 s-1")
    ds.to_netcdf(path)


def test_explore2_resamples_like_the_v2(scratch):
    file = scratch / "ex2.nc"
    explore2_file(file)
    call = Call.local(scratch)
    box = (350000.0, 6788000.0, 352500.0, 6790500.0)
    loaded = climate.SOURCES["precipitation_explore2"](
        climate.Explore2Series(source="explore2", path=file),
        request(scratch, "precipitation", datetime(2020, 1, 2), datetime(2020, 1, 5), box),
        call,
    )
    da = loaded.fields[0]["precipitation"]
    assert da.shape == (4, 3, 3)
    assert float(da.sum()) == pytest.approx(187.40507652322572, rel=1e-13)
    assert da.values[0, 0, 0] == pytest.approx(4.460836589309934, rel=1e-13)
    assert da.values[-1, -1, -1] == pytest.approx(8.404685834539206, rel=1e-13)
    assert da.x.values[:3].tolist() == [344000.0, 352000.0, 360000.0]
    assert da.y.values[:3].tolist() == [6784000.0, 6792000.0, 6800000.0]
    assert loaded.fields[0].attrs["crs"] == "EPSG:2154"


# Station chronicles, read as the v2 reads them.
@pytest.mark.parametrize(
    ("variable", "file", "ids", "run", "count", "total", "head"),
    [
        (
            "recharge",
            "recharge_custom_NANCON_20000101_20021231_M.csv",
            ["NANCON"],
            (datetime(2000, 1, 1), datetime(2002, 12, 31)),
            36,
            35.83457554280366,
            [2.4684164979176884, 1.2727765163050158, 0.974025230975756],
        ),
        (
            "runoff",
            "runoff_custom_NANCON_20000101_20021231_M.csv",
            ["NANCON"],
            (datetime(2000, 1, 1), datetime(2002, 12, 31)),
            36,
            10.458396182637134,
            [0.1430869895778334, 0.3726860231569209, 0.1710083953135559],
        ),
    ],
)
def test_one_named_chronicle_reads_like_the_v2(variable, file, ids, run, count, total, head):
    call = Call.local(EXAMPLES)
    series = climate.FileSeries(
        source="file", path=Path(variable) / file, station_ids=ids, default_crs="EPSG:2154"
    )
    loaded = climate.SOURCES[f"{variable}_file"](series, request(EXAMPLES, variable, *run), call)
    (rec,) = loaded.records
    assert rec.values.size == count and rec.unit == "mm/day"
    assert rec.values.sum() == pytest.approx(total, rel=1e-13)
    assert rec.values[:3].tolist() == head
    assert str(rec.stamps[0]) == "2000-01-31T00:00:00"


def test_a_folder_reads_the_stations_asked_and_picks_each_chronicle():
    call = Call.local(EXAMPLES)
    series = climate.FileSeries(
        source="file", path=Path("recharge"), station_ids=["RECH01", "RECH03"]
    )
    run = (datetime(2020, 1, 1), datetime(2020, 12, 31))
    loaded = climate.SOURCES["recharge_file"](series, request(EXAMPLES, "recharge", *run), call)
    assert [r.station_id for r in loaded.records] == ["RECH01", "RECH03"]
    assert [r.values.sum() for r in loaded.records] == [
        pytest.approx(737.135, rel=1e-13),
        pytest.approx(440.9939, rel=1e-13),
    ]
    assert loaded.records[0].values[:3].tolist() == [2.2787, 1.8784, 1.7718]
    assert loaded.records[0].crs == "EPSG:4326"


def test_a_longer_station_id_keeps_its_own_chronicle():
    call = Call.local(EXAMPLES)
    series = climate.FileSeries(source="file", path=Path("recharge"), station_ids=["NANCON"])
    run = (datetime(2000, 1, 1), datetime(2002, 12, 31))
    loaded = climate.SOURCES["recharge_file"](series, request(EXAMPLES, "recharge", *run), call)
    assert loaded.records[0].path.name == "recharge_custom_NANCON_20000101_20021231_M.csv"


def test_a_zoned_date_goes_to_utc_then_naive(scratch):
    (scratch / "recharge_file_LOC.csv").write_text("id,x,y,crs,unit\nA,1,2,EPSG:2154,mm/day\n")
    (scratch / "recharge_file_A_20200101_20200102_D.csv").write_text(
        "datetime,value\n2020-01-01T00:00:00+02:00,1.0\n2020-01-02T00:00:00+02:00,2.0\n"
    )
    series = climate.FileSeries(source="file", path=Path("."))
    loaded = climate.SOURCES["recharge_file"](
        series, request(scratch, "recharge"), Call.local(scratch)
    )
    assert [str(s) for s in loaded.records[0].stamps] == [
        "2019-12-31T22:00:00",
        "2020-01-01T22:00:00",
    ]


def test_a_unit_is_converted_to_the_internal_unit(scratch):
    (scratch / "runoff_file_LOC.csv").write_text("id,x,y,crs,unit\nA,1,2,EPSG:2154,m/s\n")
    (scratch / "runoff_file_A_20200101_20200102_D.csv").write_text(
        "datetime,value\n2020-01-01,1e-8\n2020-01-02,2e-8\n"
    )
    series = climate.FileSeries(source="file", path=Path("."))
    loaded = climate.SOURCES["runoff_file"](series, request(scratch, "runoff"), Call.local(scratch))
    assert loaded.records[0].values == pytest.approx([0.864, 1.728], rel=1e-12)


def test_a_one_row_chronicle_fills_the_run_daily(scratch):
    (scratch / "recharge_file_LOC.csv").write_text("id,x,y,crs,unit\nA,1,2,EPSG:2154,mm/day\n")
    (scratch / "recharge_file_A_20200101_20200101_D.csv").write_text(
        "datetime,value\n2020-01-01,3.0\n"
    )
    loaded = climate.SOURCES["recharge_file"](
        climate.FileSeries(source="file", path=Path(".")),
        request(scratch, "recharge", datetime(2020, 1, 1), datetime(2020, 1, 4)),
        Call.local(scratch),
    )
    assert loaded.records[0].values.tolist() == [3.0] * 4


def test_a_netcdf_of_the_user_reads_like_the_v2():
    call = Call.local(EXAMPLES)
    series = climate.FileSeries(
        source="file", path=Path("recharge/recharge_grid_2020.nc"), nodata=-9999
    )
    run = (datetime(2020, 1, 1), datetime(2020, 12, 31))
    loaded = climate.SOURCES["recharge_file"](series, request(EXAMPLES, "recharge", *run), call)
    da = loaded.fields[0]["recharge"]
    assert da.shape == (12, 10, 10) and float(da.sum()) == 3000.0
    assert loaded.fields[0].attrs["crs"] == "EPSG:4326"
    assert da.attrs["source_unit"] == "mm/day" and da.attrs["units"] == "mm/day"


def test_a_big_netcdf_without_a_period_reads_whole():
    series = climate.FileSeries(
        source="file", path=Path("recharge/recharge_pyhelp_urse.nc"), nodata=-9999
    )
    loaded = climate.SOURCES["recharge_file"](
        series, request(EXAMPLES, "recharge"), Call.local(EXAMPLES)
    )
    da = loaded.fields[0]["recharge"]
    assert da.shape == (1095, 40, 40)
    assert float(da.sum()) == pytest.approx(3604364.730704855, rel=1e-9)
    assert float(np.nanmax(da.values)) == pytest.approx(105.0999984741211, rel=1e-6)


def test_synthetic_recharge_matches_the_v2_generator():
    spec_ = recharge.SyntheticSource(
        source="synthetic", values=[2.0], amplitude=1.0, period_days=365, offset=0.5, freq="D"
    )
    loaded = recharge.synthetic(
        spec_,
        request(Path("/x"), "recharge", datetime(2020, 1, 1), datetime(2020, 1, 10)),
        Call.local("/"),
    )
    assert loaded.records[0].values.tolist() == [
        2.5086068906181676,
        2.525818121447065,
        2.5430217018093737,
        2.560212533912958,
        2.5773855237432404,
        2.594535582572734,
        2.611657628468856,
        2.6287465877998963,
        2.645797396738397,
        2.662805002761673,
    ]


def test_an_end_anchored_alias_is_stamped_at_its_period_start():
    spec_ = recharge.SyntheticSource(source="synthetic", values=[1.0, 2.0, 3.0], freq="ME")
    loaded = recharge.synthetic(
        spec_,
        request(Path("/x"), "recharge", datetime(2020, 1, 15), datetime(2020, 3, 31)),
        Call.local("/"),
    )
    assert [str(s)[:10] for s in loaded.records[0].stamps] == [
        "2020-01-01",
        "2020-02-01",
        "2020-03-01",
    ]
    assert loaded.records[0].values.tolist() == [1.0, 2.0, 3.0]


def test_load_hands_the_pipeline_one_record(scratch):
    data = recharge.RechargeData(sources=[{"source": "synthetic", "values": [1.5]}])
    record = recharge.load(data, Call.local(scratch), datetime(2003, 1, 1), datetime(2003, 1, 3))
    assert record.values.tolist() == [1.5] * 3 and record.unit == "mm/day"
    assert recharge.load(recharge.RechargeData(), Call.local(scratch), None, None) is None


def test_the_options_read_a_v2_toml_table():
    data = climate.PrecipitationData.model_validate(
        {
            "date_start": "2015-01-01",
            "date_end": "2020-12-31",
            "sources": [
                {"source": "sim2", "extent": "watershed", "components": ["liquid", "solid"]},
                {"source": "explore2", "path": "p.nc"},
            ],
        }
    )
    assert data.sources[0].components == ["liquid", "solid"]
    closure = climate.VolumeClosureOptions.model_validate(
        {"factor": "gauge", "window": {"start": "2010-01-01", "end": "2011-01-01"}}
    )
    assert closure.window.end.year == 2011


# -- model/climate.py: records on periods and cells (aRch) ---------------------------------
# Expected numbers were computed once with the v2 Python (model/forcing/interpolation.py,
# area_weights.py, stations.py, recharge_scenario.py) on the same small grids.

import pandas as pd

from hydromodpy.data.source import Record as _Record
from hydromodpy.errors import ConfigError as _ConfigError
from hydromodpy.errors import DataError as _DataError
from hydromodpy.grid import Grid as _Grid
from hydromodpy.model import climate as mclimate
from hydromodpy.time import axis as _axis

MM = 1e-3 / 86400.0
# 2x2 cells, centres in the order the v2 target grid used
_CENTRES = np.array([[0.4, 1.7], [1.6, 1.7], [0.4, 0.3], [1.6, 0.3]])
_TINY = _Grid(
    vertices=_CENTRES.copy(),
    cells=np.arange(4, dtype=np.int64)[:, None],
    centres=_CENTRES,
    engine="regular",
)
# 2x2 cells over [0,2]x[0,2], vertices of the 3x3 lattice, cells in ring order
_VERTS = np.array([[0, 0], [1, 0], [2, 0], [0, 1], [1, 1], [2, 1], [0, 2], [1, 2], [2, 2]], float)
_SQUARE = _Grid(
    vertices=_VERTS,
    cells=np.array([[0, 1, 4, 3], [1, 2, 5, 4], [3, 4, 7, 6], [4, 5, 8, 7]], dtype=np.int64),
    centres=np.array([[0.5, 0.5], [1.5, 0.5], [0.5, 1.5], [1.5, 1.5]]),
    engine="regular",
)


def test_station_mean_skips_a_missing_sample():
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
    stamps, values = mclimate.station_mean([a, b])  # v2 concat(axis=1).mean(axis=1)
    assert [str(s)[:10] for s in stamps] == ["2000-01-01", "2000-01-02", "2000-01-03"]
    assert values.tolist() == [1.0, 6.0, 11.5]


def test_on_periods_fills_and_refuses_uncovered():
    t = _axis("2003-01-01", "2003-03-31", 1, "month")
    stamps = np.array(["2003-01-05", "2003-01-06", "2003-02-10"], dtype="datetime64[s]")
    values = np.array([1.0, 3.0, 8.0])
    got = mclimate.on_periods(t, stamps, values, "ignore")
    assert got.tolist() == [2.0, 8.0, 8.0]  # March takes the sample in force
    with pytest.raises(_DataError, match="does not cover every period"):
        mclimate.on_periods(t, stamps, values, "fail")


def test_spatial_mean_leaves_the_nodata_out():
    g = mclimate.Gridded(
        None, np.array([0.0, 1.0]), np.array([0.0, 1.0]), np.array([[1.0, np.nan], [3.0, 5.0]])
    )
    _, means = mclimate.spatial_mean(g)
    assert means.tolist() == [3.0]
    with pytest.raises(_DataError, match="no valid pixel"):
        mclimate.spatial_mean(
            mclimate.Gridded(None, np.array([0.0]), np.array([0.0]), np.array([[np.nan]]))
        )


@pytest.mark.parametrize(
    ("method", "expected"),
    [
        ("nearest", [7.0, 9.0, 1.0, 3.0]),
        ("linear", [6.5, 7.7, 2.3, 3.5]),
        ("idw", [6.181863684764451, 7.133476847027886, 2.866523152972113, 3.818136315235549]),
    ],
)
def test_on_cells_interpolates_like_the_v2(method, expected):
    x = np.array([0.0, 1.0, 2.0])
    y = np.array([0.0, 1.0, 2.0])
    stack = np.arange(1.0, 10.0).reshape(1, 3, 3)
    got = mclimate.on_cells(stack, x, y, _TINY, method)
    np.testing.assert_allclose(got[0], expected, rtol=1e-15)


def test_area_weights_and_mean_match_the_v2():
    x = np.array([0.25, 0.75, 1.25, 1.75])
    y = np.array([0.25, 0.75, 1.25, 1.75])
    w = mclimate.area_weights(_SQUARE, x, y).toarray()
    # each cell shares 0.25 m2 with the four pixels it covers
    assert w.shape == (4, 16)
    assert np.unique(w[w > 0]).tolist() == [0.25]
    stack = np.arange(1.0, 17.0).reshape(1, 4, 4)
    got = mclimate.area_mean(mclimate.area_weights(_SQUARE, x, y), stack)
    np.testing.assert_allclose(got, [[3.5, 5.5, 11.5, 13.5]], rtol=1e-15)
    # a descending y axis reads the same pixels, row flipped
    wd = mclimate.area_weights(_SQUARE, x, y[::-1]).toarray()
    np.testing.assert_allclose(np.sort(wd, axis=1), np.sort(w, axis=1), rtol=1e-15)


def test_area_needs_two_centres_and_sorted_axes():
    with pytest.raises(_DataError, match="two pixel centres"):
        mclimate.area_weights(_SQUARE, np.array([0.5]), np.array([0.5, 1.5]))
    with pytest.raises(_DataError, match="not sorted"):
        mclimate.area_weights(_SQUARE, np.array([0.5, 0.4, 1.5]), np.array([0.5, 1.5]))


@pytest.mark.parametrize(
    ("method", "expected"),
    [
        ("nearest", [9.0, 9.0, 1.0, 3.0]),
        ("linear", [9.0, 9.0, 2.45, 3.65]),
        ("idw", [7.637730773933244, 7.743367159799487, 1.6864931846344486, 3.2329615861214376]),
    ],
)
def test_stations_on_cells_interpolate_like_the_v2(method, expected):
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
    got = mclimate.stations_on_cells(records, t, _TINY, method)
    np.testing.assert_allclose(got[0], [e * MM for e in expected], rtol=1e-15)
    with pytest.raises(_ConfigError, match="'area' weighs the pixels"):
        mclimate.stations_on_cells(records, t, _TINY, "area")


def test_grids_on_cells_averages_the_records_with_equal_weights():
    t = _axis("2000-01-01", "2000-01-01", 1, "day")
    x = np.array([0.0, 1.0, 2.0])
    y = np.array([0.0, 1.0, 2.0])
    g1 = mclimate.Gridded(
        np.array(["2000-01-01"], dtype="datetime64[s]"),
        x,
        y,
        np.arange(1.0, 10.0).reshape(1, 3, 3),
        source="g1",
    )
    g2 = mclimate.Gridded(
        np.array(["2000-01-01"], dtype="datetime64[s]"), x, y, np.full((1, 3, 3), 9.0), source="g2"
    )
    got = mclimate.grids_on_cells([g1, g2], t, _TINY, "nearest")
    np.testing.assert_allclose(
        got[0], [(v + 9.0) / 2 * MM for v in [7.0, 9.0, 1.0, 3.0]], rtol=1e-15
    )


def test_grids_on_cells_refuse_another_crs_and_nodata_under_a_cell():
    t = _axis("2000-01-01", "2000-01-01", 1, "day")
    x = np.array([0.0, 1.0, 2.0])
    y = np.array([0.0, 1.0, 2.0])
    g = mclimate.Gridded(
        np.array(["2000-01-01"], dtype="datetime64[s]"),
        x,
        y,
        np.arange(1.0, 10.0).reshape(1, 3, 3),
        crs="EPSG:4326",
        source="g",
    )
    grid = _Grid(_TINY.vertices, _TINY.cells, _TINY.centres, "regular", crs="EPSG:2154")
    with pytest.raises(_DataError, match="another place"):
        mclimate.grids_on_cells([g], t, grid, "nearest")
    g2 = mclimate.Gridded(
        np.array(["2000-01-01"], dtype="datetime64[s]"),
        x,
        y,
        np.full((1, 3, 3), np.nan),
        source="g2",
    )
    with pytest.raises(_DataError, match="no valid pixel"):
        mclimate.grids_on_cells([g2], t, grid, "nearest")
    vals = np.arange(1.0, 10.0).reshape(1, 3, 3)
    vals[0, 0, 0] = np.nan  # under cell 2 of _TINY (0.4, 0.3), nearest pixel (0, 0)
    g3 = mclimate.Gridded(g2.stamps, x, y, vals, crs="EPSG:2154", source="g3")
    with pytest.raises(_DataError, match="nodata pixel under"):
        mclimate.grids_on_cells([g3], t, grid, "nearest")


def test_grids_on_cells_refuse_an_impossible_peak():
    t = _axis("2000-01-01", "2000-01-01", 1, "day")
    g = mclimate.Gridded(
        np.array(["2000-01-01"], dtype="datetime64[s]"),
        np.array([0.0, 1.0]),
        np.array([0.0, 1.0]),
        np.full((1, 2, 2), 2000.0),
        crs="EPSG:2154",
        source="g",
    )
    grid = _Grid(_TINY.vertices, _TINY.cells, _TINY.centres, "regular", crs="EPSG:2154")
    with pytest.raises(_DataError, match="beyond any daily rainfall"):
        mclimate.grids_on_cells([g], t, grid, "nearest", peak_label="[data.recharge]")


def test_scenario_mean_year_and_dry_years():
    stamps = pd.date_range("2000-01-31", "2003-12-31", freq="ME").values.astype("datetime64[s]")
    values = (np.arange(48.0) + 1.0)[:, None]
    out = mclimate.scenario(values, stamps, dry_years=[2001], repeat=2, start=2002)
    # v2 scenario_values: mean year month 0 is (1+13+25+37)/4 = 19, dry years 2002..2003 take 2001's months
    assert out[:12, 0].tolist() == [19.0 + m for m in range(12)]
    assert out[24:36, 0].tolist() == [13.0 + m for m in range(12)]
    with pytest.raises(_DataError, match="of the 12 months"):
        mclimate.scenario(values[:6], stamps[:6])
    with pytest.raises(_DataError, match="does not cover"):
        mclimate.scenario(values, stamps, dry_years=[1990])
    with pytest.raises(_DataError, match="inside the run"):
        mclimate.scenario(values, stamps, dry_years=[2001], repeat=2, start=1990)


def test_closure_factor_is_the_gauge_over_the_forcing():
    days = pd.date_range("2000-01-01", "2001-01-04", freq="D").values.astype("datetime64[s]")
    gauge = (days, np.full(days.size, 1.8))
    recharge = (days, np.full(days.size, 1.0))
    runoff = (days, np.full(days.size, 0.8))
    f = mclimate.closure_factor("2000-01-01", "2001-01-04", gauge, recharge, runoff)
    assert f == pytest.approx(1.8 / 1.8, rel=1e-15)
    short = (days[:100], np.full(100, 1.0))
    with pytest.raises(_DataError, match="needs 365"):
        mclimate.closure_factor("2000-01-01", "2000-04-09", gauge, short)
    with pytest.raises(_DataError, match="both means must be positive"):
        mclimate.closure_factor("2000-01-01", "2001-01-04", (days, np.zeros(days.size)), recharge)
