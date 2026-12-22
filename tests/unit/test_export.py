"""The reductions of an export, each checked against a number computed by hand.

The run of `tests.unit.run_folders` is 20 cells of 100 m2, with `catchment_fraction`
1 on cells 0-9, 0.5 on 10-14 and 0 beyond, `head[t, l, f] = 100 + 10 l + f` (NaN on
cells 16-19), `water_table_altitude[t, f] = 50 + t`, `budget_recharge = (f + 1) *
2**-20` m3/s, and `discharge` of 2.0 m3/s at every period. Every expected value below is
written with the sums that give it, not by calling the code under test.
"""

from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from hydromodpy.runs.changes import Changes, Conversion
from hydromodpy.runs.export import Selection, _selection_of, available, check, export, reduce
from hydromodpy.runs.run import Run
from tests.unit.run_folders import N_CELLS, grid_of, make_run, time_of

TWO_MINUS_20 = 2.0**-20
# days of each month of 2002, in period order
DAYS = [31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]


@pytest.fixture
def run(tmp_path):
    return make_run(tmp_path)


def read_csv(path):
    return pd.read_csv(path)


# -- the spatial mean, weighted by the area and the catchment fraction ------------------------


def test_the_catchment_mean_of_a_head_is_area_and_fraction_weighted(run):
    # weights w = 100 * fraction: sum w = 100 * (10 * 1 + 5 * 0.5) = 1250
    # sum v w = 100 * (100 * 12.5 + (0+..+9) + 0.5 * (10+..+14)) = 100 * (1250 + 45 + 30) = 132500
    paths = export(run, {"variable": "head", "space": "catchment", "layer": 0, "time": "first"})
    frame = read_csv(paths[0])
    assert frame["head"].iloc[0] == 106.0  # 132500 / 1250


def test_the_inactive_nan_cells_do_not_weigh(run):
    # in zone "lower" (y <= 25 m) cells 16-19 hold NaN with share 1: they must not weigh.
    # sum w = 100 * (4 * 1 + 4 * 0.5) = 600 over cells 8-15
    # sum v w = 100 * ((400 + 12+13+14+15) + 0.5 * (400 + 8+9+10+11)) = 100 * (454 + 219)
    paths = export(
        run,
        {
            "variable": "head",
            "space": {"path": "zones.gpkg", "zone_id": "name"},
            "layer": 0,
            "time": "first",
            "file": "head_lower.csv",
        },
    )
    frame = read_csv(paths[0])
    lower = frame[frame["zone_id"] == "lower"]
    assert lower["head"].iloc[0] == pytest.approx(67300.0 / 600.0)


def test_the_zone_mean_reads_the_share_of_each_cell_in_the_zone(run):
    # zone "upper" (y >= 25 m): cells 0-7 share 1, cells 8-11 share 0.5
    # sum w = 100 * (8 + 4 * 0.5) = 1000; sum v w = 100 * (800 + (0+..+7) + 0.5 * (400 + 8+..+11))
    #       = 100 * (800 + 28 + 219) = 104700
    paths = export(
        run,
        {
            "variable": "head",
            "space": {"path": "zones.gpkg", "zone_id": "name"},
            "layer": 0,
            "time": "first",
        },
    )
    frame = read_csv(paths[0])
    upper = frame[frame["zone_id"] == "upper"]
    assert upper["head"].iloc[0] == pytest.approx(104700.0 / 1000.0)  # 104.7


def test_the_points_export_reads_the_field_at_each_station(run):
    paths = export(run, {"variable": "head", "space": "points", "layer": 1, "time": "first"})
    frame = read_csv(paths[0])
    values = dict(zip(frame["station_id"], frame["head"]))
    assert values["NANCON"] == 110.0  # face 0, layer 1: 100 + 10 + 0
    assert values["F4"] == 124.0  # face 14, layer 1: 100 + 10 + 14


# -- the extensive field is summed over space, never averaged ----------------------------------


def test_an_extensive_field_is_summed_over_the_catchment_even_with_statistic_mean(run):
    # sum (f + 1) * fraction = (1+..+10) + 0.5 * (11+..+15) = 55 + 32.5 = 87.5, times 2**-20
    paths = export(
        run,
        {"variable": "budget_recharge", "space": "catchment", "layer": 0, "time": "first"},
    )
    frame = read_csv(paths[0])
    assert frame["budget_recharge"].iloc[0] == pytest.approx(87.5 * TWO_MINUS_20)
    assert frame["units"].iloc[0] == "m3 s-1"  # a flux stays a flux, it is not averaged


def test_an_extensive_field_sums_over_a_zone_with_the_cell_share(run):
    # zone "upper": (1+..+8) + 0.5 * (9+10+11+12) = 36 + 21 = 57, times 2**-20
    paths = export(
        run,
        {
            "variable": "budget_recharge",
            "space": {"path": "zones.gpkg", "zone_id": "name"},
            "layer": 0,
            "time": "first",
        },
    )
    frame = read_csv(paths[0])
    upper = frame[frame["zone_id"] == "upper"]
    assert upper["budget_recharge"].iloc[0] == pytest.approx(57.0 * TWO_MINUS_20)


# -- the time reduction, weighted by the length of the periods ----------------------------------


def test_the_time_mean_is_weighted_by_the_days_of_each_month(run):
    # each instant is 50 + t in the catchment; sum t * d_t = 2017 over 365 days
    paths = export(run, {"variable": "water_table_altitude", "space": "catchment", "every": "run"})
    frame = read_csv(paths[0])
    assert frame["water_table_altitude"].iloc[0] == pytest.approx(50.0 + 2017.0 / 365.0)


def test_a_sum_over_time_turns_the_rate_into_a_volume_and_says_the_unit(run):
    # 2.0 m3/s over 365 days = 2.0 * 31 536 000 s = 63 072 000 m3
    paths = export(run, {"variable": "discharge", "every": "run", "statistic": "sum"})
    frame = read_csv(paths[0])
    assert frame["discharge"].iloc[0] == 63_072_000.0
    assert frame["unit"].iloc[0] == "m3"
    assert frame["units"].iloc[0] == "m3"
    assert frame["statistic"].iloc[0] == "sum"


def test_the_median_and_the_quantiles_over_time_are_weighted(run):
    # cumulative days: 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334, 365
    # median: first cum >= 0.5 * 365 = 182.5 is 212 at t = 6 -> 56
    # p10: first cum >= 36.5 is 59 at t = 1 -> 51 ; p90: first cum >= 328.5 is 334 at t = 10 -> 60
    for statistic, expected in (("median", 56.0), ("p10", 51.0), ("p90", 60.0)):
        paths = export(
            run,
            {
                "variable": "water_table_altitude",
                "space": "catchment",
                "every": "run",
                "statistic": statistic,
            },
        )
        frame = read_csv(paths[0])
        assert frame["water_table_altitude"].iloc[0] == expected


def test_a_period_ending_on_the_first_of_february_belongs_to_january(run):
    paths = export(
        run,
        {"variable": "water_table_altitude", "space": "catchment", "every": "month"},
    )
    frame = read_csv(paths[0])
    labels = sorted(frame["time"].unique())
    assert labels[0] == "2002-01"  # the period [2002-01-01, 2002-02-01) ends on 1 Feb 00:00
    assert labels == [f"2002-{m:02d}" for m in range(1, 13)]


def test_a_steady_period_of_one_second_does_not_count_as_a_month():
    # two periods: 31 days and 1 second; values 10 and 30 on one cell
    grid = grid_of()
    import xarray as xr

    field = xr.DataArray(
        [[10.0, 20.0], [30.0, 40.0]],
        dims=("time", "face"),
        coords={"time": np.array([2678400, 2678401], dtype="datetime64[s]")},
        name="head",
    )
    bounds = np.array([[0, 2678400], [2678400, 2678401]], dtype="int64")
    reduced = reduce(
        field,
        grid,
        variable="head",
        statistic="mean",
        every="run",
        selection=Selection(np.array([0, 1]), bounds),
    )
    values = np.asarray(reduced.data.values)
    # (10 * 2678400 + 30 * 1) / 2678401 and (20 * 2678400 + 40 * 1) / 2678401
    assert values[0, 0] == pytest.approx(26_784_030.0 / 2_678_401.0)
    assert values[0, 1] == pytest.approx(53_568_040.0 / 2_678_401.0)


def test_min_and_max_over_time_are_the_plain_extremes(run):
    paths = export(
        run,
        {
            "variable": "water_table_altitude",
            "space": "catchment",
            "every": "run",
            "statistic": "max",
        },
    )
    assert read_csv(paths[0])["water_table_altitude"].iloc[0] == 61.0  # 50 + 11


# -- what the result says, and where it goes ------------------------------------------------------


def test_the_csv_carries_the_statistic_the_units_and_the_space_and_a_dot_decimal(run):
    paths = export(
        run,
        {
            "variable": "budget_recharge",
            "space": "catchment",
            "layer": 0,
            "every": "run",
            "statistic": "sum",
        },
    )
    text = paths[0].read_text(encoding="utf-8")
    assert text.splitlines()[0].split(",") == [
        "zone_id",
        "time",
        "budget_recharge",
        "statistic",
        "units",
        "space",
    ]
    # 87.5 * 2**-20 m3/s over 365 days = 87.5 * 31 536 000 * 2**-20 m3, written with a dot
    assert str(87.5 * 31_536_000 * TWO_MINUS_20) in text
    frame = read_csv(paths[0])
    assert frame["units"].iloc[0] == "m3"
    assert frame["space"].iloc[0] == "catchment"


def test_the_netcdf_says_the_cell_methods(run):
    import xugrid

    paths = export(
        run,
        {"variable": "head", "time": "first", "layer": 0, "format": "netcdf", "file": "point.nc"},
    )
    with xugrid.open_dataset(paths[0]) as dataset:
        assert dataset["head"].attrs["cell_methods"] == "time: point area: mean"
        dataset.close()
    paths = export(
        run,
        {"variable": "head", "layer": 0, "every": "run", "format": "netcdf", "file": "mean.nc"},
    )
    with xugrid.open_dataset(paths[0]) as dataset:
        assert dataset["head"].attrs["cell_methods"] == "time: mean area: mean"
        dataset.close()


def test_the_format_comes_from_the_extension_of_the_file(run):
    paths = export(
        run,
        {"variable": "head", "layer": 0, "time": "first", "space": "catchment", "file": "h.csv"},
    )
    assert paths[0].name == "h.csv"
    assert paths[0].parent == run.path / "exports"


def test_a_relative_folder_is_read_from_the_exports_of_the_run(run):
    paths = export(run, {"variable": "discharge", "folder": "series"})
    assert paths[0] == run.path / "exports" / "series" / "discharge.csv"


def test_an_existing_file_is_replaced(run):
    first = export(run, {"variable": "discharge", "time": "first"})
    second = export(run, {"variable": "discharge", "time": "last"})
    assert first == second
    frame = read_csv(first[0])
    assert frame["time"].iloc[0] == "2003-01-01"  # the last period, not the first


def test_the_index_lists_the_requests_with_their_digest_and_their_date(run):
    export(run, {"variable": "discharge", "every": "run", "statistic": "sum"})
    export(run, {"variable": "budgets"})
    index = json.loads((run.path / "exports" / "index.json").read_text())
    entries = index["exports"]
    assert len(entries) == 2
    assert entries[0]["request"]["variable"] == "discharge"
    entry = entries[0]
    assert entry["date"] and entry["conversions"] == []
    digest = entry["files"][0]
    assert digest["path"] == "exports/discharge.csv"
    import hashlib

    assert digest["sha256"] == hashlib.sha256((run.path / digest["path"]).read_bytes()).hexdigest()
    # the same request again replaces its entry, it does not pile up
    export(run, {"variable": "discharge", "every": "run", "statistic": "sum"})
    index = json.loads((run.path / "exports" / "index.json").read_text())
    assert len(index["exports"]) == 2


def test_the_sealed_part_of_the_run_does_not_change(run):
    export(run, {"variable": "head", "time": "last", "layer": 2, "format": "netcdf"})
    export(run, {"variable": "budgets", "format": "parquet"})
    assert run.problems() == []


def test_an_old_name_of_a_variable_is_accepted_and_the_file_carries_the_new_one(run):
    renamed = Run(
        run.path,
        changes=Changes(conversions=(Conversion(1, "field", "topography", "ground_altitude"),)),
    )
    paths = export(renamed, {"variable": "topography", "space": "catchment"})
    assert paths[0].name == "ground_altitude.csv"
    index = json.loads((run.path / "exports" / "index.json").read_text())
    entry = [e for e in index["exports"] if e["request"]["variable"] == "topography"][-1]
    assert entry["conversions"] == [
        {"document": "field", "old": "topography", "new": "ground_altitude"}
    ]


def test_deliver_to_is_kept_in_the_request(run):
    (path,) = export(run, {"variable": "discharge", "deliver_to": ["out"]})
    assert (run.path.parent.parent / "out" / path.name).read_bytes() == path.read_bytes()
    index = json.loads((run.path / "exports" / "index.json").read_text())
    entry = [e for e in index["exports"] if e["request"]["variable"] == "discharge"][-1]
    assert entry["request"]["deliver_to"] == ["out"]


def test_a_table_and_a_series_export_as_they_are(run):
    paths = export(run, {"variable": "budgets", "format": "parquet"})
    frame = pd.read_parquet(paths[0])
    assert frame["term"].tolist() == ["budget_recharge", "budget_drain"]
    paths = export(run, {"variable": "stage", "time": "first"})
    frame = read_csv(paths[0])
    assert frame["stage"].iloc[0] == 20.0  # 20 + t at t = 0
    assert frame["station_id"].iloc[0] == "LAKE1"


def test_available_lists_what_the_run_holds(run):
    frame = available(run)
    kinds = dict(zip(frame["name"], frame["kind"]))
    assert kinds["head"] == "field"
    assert kinds["budgets"] == "table"
    assert kinds["discharge"] == "series"
    assert kinds["mesh"] == "mesh"
    units = dict(zip(frame["name"], frame["units"]))
    assert units["budget_recharge"] == "m3 s-1"


def test_check_accepts_a_well_formed_request():
    options = check(
        {"variable": "head", "time": "2002-10-15", "format": "geotiff", "resolution": 75.0}
    )
    assert options.statistic == "mean"


def test_a_period_selects_every_period_it_overlaps(run):
    paths = export(
        run,
        {
            "variable": "water_table_altitude",
            "space": "catchment",
            "period": ("2002-01-01", "2002-03-31"),
        },
    )
    frame = read_csv(paths[0])
    # periods of January, February and March 2002: ends 2002-02-01, 2002-03-01, 2002-04-01
    assert frame["time"].tolist() == ["2002-02-01", "2002-03-01", "2002-04-01"]
    assert frame["water_table_altitude"].tolist() == [50.0, 51.0, 52.0]


def test_a_sum_over_time_of_a_rate_in_m_per_s_gives_m():
    # recharge_rate is a rate in m s-1: summed over the periods it is a depth in m
    import xarray as xr

    grid = grid_of()
    ends, bounds, _ = time_of()
    field = xr.DataArray(
        np.broadcast_to(1.0e-8, (len(ends), N_CELLS)),
        dims=("time", "face"),
        coords={"time": ends.astype("datetime64[s]")},
        name="recharge_rate",
    )
    reduced = reduce(
        field,
        grid,
        variable="recharge_rate",
        statistic="sum",
        every="run",
        selection=Selection(np.arange(len(ends)), bounds),
    )
    assert reduced.units == "m"  # m s-1 times s
    # 1e-8 m/s over 365 days = 1e-8 * 31 536 000 m
    assert float(np.asarray(reduced.data.values)[0, 0]) == pytest.approx(1.0e-8 * 31_536_000.0)


# -- several variables in one file ----------------------------------------------------------------


@pytest.mark.parametrize("order", [["head", "cell_area"], ["cell_area", "head"]])
def test_a_list_with_one_netcdf_file_holds_every_field(run, order):
    import xugrid

    names = [*order, "water_table_depth", "seepage_mask"]
    paths = export(run, {"variable": names, "file": "watertable.nc"})
    assert paths == [run.path / "exports" / "watertable.nc"]
    with xugrid.open_dataset(paths[0]) as dataset:
        assert dataset["head"].sizes == {"time": 12, "layer": 3, dataset["head"].dims[-1]: 20}
        assert "time" not in dataset["cell_area"].dims
        assert float(dataset["cell_area"].values[3]) == 100.0
        # ground at 60 m, water table at 50 + t: 10 m deep in January, at the ground in December
        assert dataset["water_table_depth"].values[[0, -1], 0].tolist() == [10.0, 0.0]


def test_a_list_with_one_geopackage_holds_one_layer_per_field(run):
    import geopandas as gpd

    request = {"layer": 0, "time": "first", "file": "maps.gpkg"}
    export(run, {"variable": ["head", "water_table_altitude"], **request})
    path = run.path / "exports" / "maps.gpkg"
    assert set(gpd.list_layers(path)["name"]) == {"head", "water_table_altitude"}
    # an existing file is replaced, not completed
    export(run, {"variable": "head", **request})
    assert gpd.list_layers(path)["name"].tolist() == ["head"]


# -- layers of the catchment, terrain rasters and dated tables ------------------------------------


@pytest.mark.parametrize(
    ("format_name", "suffix"),
    [(None, ".gpkg"), ("shapefile", ".shp"), ("parquet", ".parquet")],
)
def test_a_layer_reads_back_and_reprojects(run, format_name, suffix):
    import geopandas as gpd

    request = {"variable": "catchment", "crs": "EPSG:4326"}
    if format_name:
        request["format"] = format_name
    path = export(run, request)[0]
    assert path.name == f"catchment{suffix}"
    frame = gpd.read_parquet(path) if suffix == ".parquet" else gpd.read_file(path)
    assert frame.crs.to_epsg() == 4326
    assert frame.to_crs("EPSG:2154").area.iloc[0] == pytest.approx(600.0, rel=1e-4)


def test_two_layers_share_one_geopackage(run):
    import geopandas as gpd

    path = export(run, {"variable": ["catchment", "stream_network"], "file": "site.gpkg"})[0]
    assert set(gpd.list_layers(path)["name"]) == {"catchment", "stream_network"}
    lines = gpd.read_file(path, layer="stream_network")
    # the two reaches share their FID, which is not the key of the file
    assert lines["FID"].tolist() == [1, 1] and lines.length.tolist() == [20.0, 20.0]


def test_a_terrain_raster_keeps_its_own_pixels(run):
    import rasterio

    path = export(run, {"variable": "terrain/watershed_dem"})[0]
    assert path == run.path / "exports" / "watershed_dem.tif"
    with rasterio.open(path) as src:
        band = src.read(1)
        assert tuple(src.transform)[:6] == (10.0, 0.0, 0.0, 0.0, -10.0, 50.0)
        assert src.crs.to_epsg() == 2154 and src.nodata == -9999.0
    assert band.tolist() == [[1, 2, 3, 4], [5, 6, -9999, 7], [8, 9, 10, 11]]
    path = export(run, {"variable": "terrain/watershed_dem", "crs": "EPSG:4326"})[0]
    with rasterio.open(path) as src:
        assert src.crs.to_epsg() == 4326


def test_dated_records_export_to_csv_and_follow_the_period(run):
    path = export(run, {"variable": "records", "period": ("2002-03-01", "2002-03-31")})[0]
    frame = read_csv(path)
    assert frame["value"].tolist() == [2.5]
    assert frame["time"].tolist() == ["2002-03-15 00:00:00"]


def test_solute_picks_one_of_two_and_names_the_file(tmp_path):
    run = make_run(tmp_path, solutes=("nitrate", "chloride"))
    request = {"variable": "concentration", "space": "catchment", "layer": 0, "time": "first"}
    for solute, value in (("nitrate", 1.0), ("chloride", 2.0)):
        path = export(run, {**request, "solute": solute})[0]
        assert path.name == f"concentration_{solute}.csv"
        assert read_csv(path)["concentration"].tolist() == [value]


def test_a_raster_has_one_pixel_per_cell_when_the_cell_size_is_not_round(tmp_path):
    import rasterio

    grid = grid_of()
    side = 2.3  # the width is 4.000000000000001 cells in floats
    scaled = replace(grid, vertices=grid.vertices * side, centres=grid.centres * side)
    paths = export(
        make_run(tmp_path, grid=scaled),
        {"variable": "head", "layer": 0, "time": "2002-10-15", "format": "geotiff"},
    )
    with rasterio.open(paths[0]) as raster:
        assert raster.shape == grid.shape


@pytest.mark.parametrize(("last", "steps"), [("2003-01-02", 48), ("2003-01-02T00:00", 25)])
def test_a_period_takes_its_last_day_whole(last, steps):
    ends = np.datetime64("2003-01-01T01", "s") + np.arange(72) * np.timedelta64(1, "h")
    begins = ends - np.timedelta64(1, "h")
    data = {"time_bounds": SimpleNamespace(values=np.column_stack([begins, ends]))}
    run = SimpleNamespace(dataset=lambda: data, name="hourly")
    assert _selection_of(run, None, ("2003-01-01", last)).indices.size == steps
