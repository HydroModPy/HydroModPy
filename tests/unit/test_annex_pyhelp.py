"""Unit tests of the pyhelp annex: input files, readers, weather contracts, runs.

The HELP output used by the reader tests is a short excerpt kept as text below, in the
fixed-width layout of HELP 3.07: three daily rows (one with two draining subprofiles, so
two DRAIN columns), one monthly block, the initial soil water content and the final water
storage. The numbers close the water balance exactly: 3 days of 10 mm rain, 2 mm
evapotranspiration, 1 mm runoff, 4 mm recharge per day, and a storage gain of 0.9 cm, so
P = ET + runoff + recharge + dS at 30 = 6 + 3 + 12 + 9.

Tests that run the Fortran are skipped, never failed, when the HELP3O binary is not
available (no pinned build for this platform, or no network to download it).
"""

from __future__ import annotations

import calendar
import inspect
import io
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import xarray as xr

from hydromodpy.errors import DataError, NotFoundError, SolverError
from hydromodpy_annex import pyhelp
from hydromodpy_annex.pyhelp import binary, simulate
from hydromodpy_annex.pyhelp import weather as weather_mod
from hydromodpy_annex.pyhelp.simulate import d10_lines, d11_lines
from hydromodpy_annex.pyhelp.weather import write_weather_files

ONE_YEAR = pd.date_range("2020-01-01", "2020-12-31", freq="D")  # 2020 is a leap year
assert len(ONE_YEAR) == 366


def _weather_csv(
    path: Path,
    values,
    fmt: str = "{:.4f}",
    header: str = "Latitude (dd),48.0\nLongitude (dd),-1.5\n\n",
) -> None:
    with Path(path).open("w") as fh:
        fh.write(header)
        for date, value in zip(ONE_YEAR, values):
            fh.write(date.strftime("%d/%m/%Y") + "," + fmt.format(value) + "\n")


def _weather(scratch: Path, rain=1.5, temp=10.0, rad=12.0, cols=((48.0, -1.5),)):
    index = pd.DatetimeIndex(ONE_YEAR, name="date")
    columns = pd.MultiIndex.from_tuples(cols, names=["lat_dd", "lon_dd"])

    def make(value):
        return pd.DataFrame(np.full((len(index), len(cols)), value), index=index, columns=columns)

    return pyhelp.Weather(make(rain), make(temp), make(rad))


def _grid_row(**overrides) -> pd.Series:
    row = {
        "cid": "1",
        "lat_dd": 48.0,
        "lon_dd": -1.5,
        "x": 2000.0,
        "y": 1000.0,
        "run": 1,
        "context": 1,
    }
    row.update(
        pyhelp.Soil(
            CN=55.0, layers=(pyhelp.Layer(), pyhelp.Layer(lay_type=2, thick=200.0))
        ).as_columns()
    )
    row.update(overrides)
    return pd.Series(row)


def _grid(frames) -> pd.DataFrame:
    grid = pd.DataFrame(frames)
    grid.attrs["crs"] = "EPSG:2154"
    grid.attrs["transform"] = (25.0, 0.0, 1987.5, 0.0, -25.0, 2012.5)
    return grid


def _binary_available() -> bool:
    """False when the pinned binary is missing or cannot be downloaded here."""
    try:
        pyhelp.help3o()
    except (SolverError, DataError):
        return False
    return True


needs_binary = pytest.mark.skipif(
    not _binary_available(), reason="the HELP3O binary is not available here"
)


# -- the pins and the bundles of the binary (points 1, 2) ----------------------------------


def test_every_pin_is_64_hex_characters():
    for asset, pin in binary.HELP3O_ASSETS.items():
        assert len(pin) == 64, asset
        assert all(c in "0123456789abcdef" for c in pin), asset


def test_unpack_bundle_tar_gz_and_zip(scratch: Path):
    payload = {
        "HELP3O.cpython-313-macosx_arm64.so": b"\x7fELF-fake",
        "libgfortran.dylib": b"dylib-fake",
    }
    for name, opener in (("b.tar.gz", "tar"), ("b.zip", "zip")):
        outdir = scratch / (name + ".unpacked")
        archive = scratch / name
        if opener == "tar":
            with tarfile.open(archive, "w:gz") as tar:
                for member, data in payload.items():
                    info = tarfile.TarInfo(member)
                    info.size = len(data)
                    tar.addfile(info, io.BytesIO(data))
        else:
            with zipfile.ZipFile(archive, "w") as zipped:
                for member, data in payload.items():
                    zipped.writestr(member, data)
        out = binary._unpack_bundle(archive, outdir)
        assert out.is_dir()
        for member, data in payload.items():
            assert (out / member).read_bytes() == data


# -- the input files against known lines -------------------------------------------------


def test_d11_lines():
    lines = d11_lines(_grid_row())
    assert lines[0] == " 2"
    assert lines[1] == "1" + " " * 39
    assert lines[2] == (
        f"{48.0:<10.2f}{140:>4}{280:>4}{2.4:>7.2f}{44.5:>8.1f}{2.5:>5.1f}"
        f"{60.0:>5.1f}{65.0:>5.1f}{70.0:>5.1f}{70.0:>5.1f}"
    )


def test_d10_lines_two_layers():
    lines = d10_lines(_grid_row())
    assert lines[0] == "1" + " " * 59
    assert lines[1] == f"{2:>2}{0:>2}{0:>10.0f}{6.25:>10.0f}{100:>6.0f}{1:>2}"
    assert lines[2] == f"{55.0:>7.0f}"
    assert lines[3] == (
        f"{1:>2}{100:>7.0f}{0:>4}{0.45:>6.3f}{0.23:>6.3f}{0.116:>6.3f}{'':>6}{0.0:>16.14f}"
    )
    assert lines[4] == f"{50.0:>7.0f}{35.0:>6.2f}{'':>6}{0:>3}{'':>13}{'':>7}{'':>7}{'':>2}{'':>14}"
    assert lines[5].startswith(f"{2:>2}{200:>7.0f}")  # the second layer keeps its HELP type


def test_d10_lines_refuses_missing_value_before_any_clamp():
    # a thickness of -9999 must be refused, not silently clamped to the 10 cm minimum
    with pytest.raises(DataError, match="-9999"):
        d10_lines(_grid_row(thick1=-9999.0))
    with pytest.raises(DataError, match="-9999"):
        d10_lines(_grid_row(poro2=-9999.0))


def test_d10_lines_refuses_layer_type_outside_help():
    with pytest.raises(DataError, match="lay_type 7"):
        d10_lines(_grid_row(lay_type1=7))


def test_weather_files_known_lines_and_rank_names(scratch: Path):
    weather = _weather(scratch)
    points = {"D4": (48.0, -1.5), "D7": (48.0, -1.5), "D13": (48.0, -1.5)}
    paths = write_weather_files(weather, scratch / "weather", points)
    assert sorted(p.name for p in paths.values()) == ["0000.D13", "0000.D4", "0000.D7"]
    d4 = paths["D4"].read_text().splitlines()
    assert d4[0] == " 3"
    assert d4[1] == " 2"
    assert d4[2] == "precip at 48.0 ; -1.5" + " " * 19
    assert d4[3] == ""
    assert len(d4) == 4 + 37  # one header block of 37 rows per year
    assert d4[4] == f"{2020:>10}" + f"{1.5:>5.1f}" * 10
    d7 = paths["D7"].read_text().splitlines()
    assert d7[4] == f"{2020:>5}" + f"{10.0:>6.1f}" * 10
    d13 = paths["D13"].read_text().splitlines()
    assert d13[3] == f"{48.0:>6.2f}"  # the latitude is read only with the solar radiation
    assert d13[4] == f"{2020:>5}" + f"{12.0:>6.2f}" * 10


def test_weather_files_of_two_close_points_get_two_files(scratch: Path):
    weather = _weather(scratch, cols=((48.01, -1.5), (48.04, -1.5)))
    weather.precip.iloc[:, 1] = 5.0
    folder = scratch / "weather"
    for lat in (48.01, 48.04):
        points = {
            ext: weather_mod.nearest_column(getattr(weather, attr), lat, -1.5)
            for ext, attr in weather_mod.EXT_SERIES.items()
        }
        write_weather_files(weather, folder, points)
    names = sorted(p.name for p in folder.iterdir())
    assert names == ["0000.D13", "0000.D4", "0000.D7", "0001.D13", "0001.D4", "0001.D7"]
    assert "1.5" in (folder / "0000.D4").read_text().splitlines()[4]
    assert "5.0" in (folder / "0001.D4").read_text().splitlines()[4]


# -- the weather contracts (points 7, 8, 9, 11, 12) ----------------------------------------


def test_weather_from_csv_reads(scratch: Path):
    _weather_csv(scratch / "precip.csv", np.full(366, 1.5))
    _weather_csv(scratch / "airtemp.csv", np.full(366, 10.0), "{:.3f}")
    _weather_csv(scratch / "solrad.csv", np.full(366, 12.0))
    weather = pyhelp.weather_from_csv(
        scratch / "precip.csv", scratch / "airtemp.csv", scratch / "solrad.csv"
    )
    assert weather.precip.shape == (366, 1)
    assert list(weather.precip.columns) == [(48.0, -1.5)]
    assert weather.precip.index[0] == pd.Timestamp("2020-01-01")
    assert weather.precip.iloc[0, 0] == pytest.approx(1.5)


def test_weather_refuses_incomplete_year_nan_gap_and_duplicate(scratch: Path):
    _weather_csv(scratch / "precip.csv", np.full(366, 1.5))
    _weather_csv(scratch / "airtemp.csv", np.full(366, 10.0), "{:.3f}")
    _weather_csv(scratch / "solrad.csv", np.full(366, 12.0))
    good = (scratch / "precip.csv", scratch / "airtemp.csv", scratch / "solrad.csv")

    for name in ("precip", "airtemp", "solrad"):
        _weather_csv(scratch / f"short_{name}.csv", np.full(365, 1.5))
    with pytest.raises(DataError, match="year 2020 holds 365 daily values"):
        pyhelp.weather_from_csv(
            scratch / "short_precip.csv",
            scratch / "short_airtemp.csv",
            scratch / "short_solrad.csv",
        )

    values = np.full(366, np.nan)
    values[10] = 1.5
    _weather_csv(scratch / "nan.csv", values)
    with pytest.raises(DataError, match="NaN on 2020-01-01"):
        pyhelp.weather_from_csv(scratch / "nan.csv", *good[1:])

    # a gap year: 2020 then 2022, the first missing day is named
    index = pd.DatetimeIndex(ONE_YEAR).append(pd.date_range("2022-01-01", "2022-12-31", freq="D"))
    _weather_csv(scratch / "gap.csv", np.full(len(index), 1.5))
    with (scratch / "gap.csv").open() as fh:
        lines = fh.read().splitlines()
    with (scratch / "gap.csv").open("w") as fh:
        fh.write("\n".join(lines[:3] + [d.strftime("%d/%m/%Y") + ",1.5" for d in index]) + "\n")
    with pytest.raises(DataError, match="misses 2021-01-01"):
        pyhelp.weather_from_csv(scratch / "gap.csv", *good[1:])

    # a duplicated day plus a missing day passes no more
    days = [d.strftime("%d/%m/%Y") for d in ONE_YEAR]
    days[40] = days[39]
    _weather_csv(scratch / "dup.csv", np.full(366, 1.5))
    with (scratch / "dup.csv").open() as fh:
        lines = fh.read().splitlines()
    with (scratch / "dup.csv").open("w") as fh:
        fh.write("\n".join(lines[:3] + [d + ",1.5" for d in days]) + "\n")
    with pytest.raises(DataError, match="twice"):
        pyhelp.weather_from_csv(scratch / "dup.csv", *good[1:])


def test_weather_from_csv_refuses_missing_file_and_bad_header(scratch: Path):
    _weather_csv(scratch / "airtemp.csv", np.full(366, 10.0), "{:.3f}")
    _weather_csv(scratch / "solrad.csv", np.full(366, 12.0))
    with pytest.raises(NotFoundError, match="E211"):
        pyhelp.weather_from_csv(
            scratch / "nope.csv", scratch / "airtemp.csv", scratch / "solrad.csv"
        )
    _weather_csv(scratch / "noheader.csv", np.full(366, 1.5), header="")
    with pytest.raises(DataError, match="Latitude and Longitude"):
        pyhelp.weather_from_csv(
            scratch / "noheader.csv", scratch / "airtemp.csv", scratch / "solrad.csv"
        )
    _weather_csv(scratch / "notadate.csv", np.full(366, 1.5))
    with (scratch / "notadate.csv").open() as fh:
        lines = fh.read().splitlines()
    with (scratch / "notadate.csv").open("w") as fh:
        fh.write("\n".join(lines[:3] + ["notadate,1.5"] * 366) + "\n")
    with pytest.raises(DataError, match="date"):
        pyhelp.weather_from_csv(
            scratch / "notadate.csv", scratch / "airtemp.csv", scratch / "solrad.csv"
        )


def _era5_folder(scratch: Path, accumulation_kind: str, lons=(-1.5,), rad_lons=None) -> Path:
    """One synthetic ERA5 folder of 2020, tp/ssrd sawtooth or constant, t2m constant."""
    hours = pd.date_range("2020-01-01 00:00", "2020-12-31 23:00", freq="h")
    hod = ((hours.hour - 1) % 24) + 1  # the 00:00 stamp closes the previous day
    root = scratch / f"era5_{accumulation_kind}_{len(lons)}_{len(rad_lons or lons)}"
    for folder, var in (("precipitation", "tp"), ("temperature", "t2m"), ("radiation", "ssrd")):
        if var == "t2m":
            values = np.full(len(hours), 283.15)
        else:
            step = 1e-4 if var == "tp" else 5e5  # 2.4 mm/day and 12 MJ/m2/day
            values = (
                step * np.array(hod, float)
                if accumulation_kind == "day"
                else np.full(len(hours), step)
            )
        points = rad_lons if (folder == "radiation" and rad_lons) else lons
        da = xr.DataArray(
            np.repeat(values[:, None, None], len(points), 2),
            coords={
                "valid_time": hours,
                "latitude": [48.0],
                "longitude": list(points),
            },
            dims=("valid_time", "latitude", "longitude"),
            name=var,
        )
        (root / folder).mkdir(parents=True)
        da.to_netcdf(root / folder / "a.nc")
    return root


@pytest.mark.parametrize("kind", ["day", "hour"])
def test_weather_from_era5_reads_the_hourly_fields_as_they_are(scratch: Path, kind):
    root = _era5_folder(scratch, kind)
    weather = pyhelp.weather_from_era5(root, accumulation=kind)
    precip = weather.precip.iloc[:, 0]
    assert len(precip) == 366
    # 2.4 mm/day every day: the first hour of each day is counted, the 00:00 stamp goes
    # to the day before, so the last day of a file that stops at 23:00 is one hour short
    assert precip.iloc[0] == pytest.approx(2.4)
    assert precip.iloc[100] == pytest.approx(2.4)
    assert weather.solrad.iloc[0, 0] == pytest.approx(12.0)
    assert weather.airtemp.iloc[0, 0] == pytest.approx(10.0)


def test_the_first_hour_of_a_day_owes_nothing_to_the_day_before(scratch: Path):
    root = _era5_folder(scratch, "day")
    file = root / "precipitation" / "a.nc"
    da = xr.open_dataarray(file).load()
    da[:] = 0.0
    da.loc[{"valid_time": slice("2020-01-05 01:00", "2020-01-06 00:00")}] = 0.001
    da.loc[{"valid_time": slice("2020-01-06 01:00", "2020-01-07 00:00")}] = 0.003
    da.close()
    file.unlink()
    da.to_netcdf(file)
    precip = pyhelp.weather_from_era5(root, accumulation="day").precip.iloc[:, 0]
    assert precip.iloc[4:7].tolist() == pytest.approx([1.0, 3.0, 0.0])


def _rewritten(file: Path, change) -> None:
    """The file with its values changed in place."""
    da = xr.open_dataarray(file).load()
    da.close()
    file.unlink()
    change(da).to_netcdf(file)


@pytest.mark.parametrize("missing", ["nan", "absent"])
@pytest.mark.parametrize("kind", ["day", "hour"])
def test_a_missing_hour_is_not_a_dry_hour(scratch: Path, kind, missing):
    root = _era5_folder(scratch, kind)

    def lose(da):
        lost = (da.valid_time >= np.datetime64("2020-03-05T03")) & (
            da.valid_time < np.datetime64("2020-03-05T09")
        )
        return da.where(~lost) if missing == "nan" else da.sel(valid_time=~lost)

    _rewritten(root / "precipitation" / "a.nc", lose)
    with pytest.raises(DataError, match="the first missing day is 2020-03-05"):
        pyhelp.weather_from_era5(root, accumulation=kind)


def test_a_point_over_the_sea_is_left_out(scratch: Path):
    root = _era5_folder(scratch, "hour", lons=(-1.5, -1.4))
    for file in root.rglob("a.nc"):
        _rewritten(file, lambda da: da.where(da.longitude < -1.45))
    weather = pyhelp.weather_from_era5(root, accumulation="hour")
    assert [list(one.columns) for one in (weather.precip, weather.solrad)] == [[(48.0, -1.5)]] * 2


def test_weather_from_era5_refuses_to_guess_the_accumulation(scratch: Path):
    root = _era5_folder(scratch, "day")
    with pytest.raises(DataError, match="accumulation"):
        pyhelp.weather_from_era5(root)
    with pytest.raises(DataError, match="unknown"):
        pyhelp.weather_from_era5(root, accumulation="month")
    # an attribute of the file decides when the argument is absent
    da = xr.load_dataset(root / "precipitation" / "a.nc")
    da["tp"].attrs["accumulation"] = "since_start_of_day"
    da.to_netcdf(root / "precipitation" / "a.nc")
    weather = pyhelp.weather_from_era5(root)
    assert weather.precip.iloc[0, 0] == pytest.approx(2.4)
    # an argument that contradicts the attribute is refused
    with pytest.raises(DataError, match="declare"):
        pyhelp.weather_from_era5(root, accumulation="hour")


def test_weather_from_era5_wraps_longitudes_and_picks_per_variable(scratch: Path):
    root = _era5_folder(scratch, "hour", lons=(0.0, 358.5), rad_lons=(-1.6,))
    import geopandas as gpd
    from shapely.geometry import box

    catchment = scratch / "c.gpkg"
    gpd.GeoDataFrame(geometry=[box(-1.55, 47.95, -1.45, 48.05)], crs=4326).to_file(catchment)
    weather = pyhelp.weather_from_era5(root, catchment, accumulation="hour")
    # 358.5 is -1.5 once wrapped, so it is the point nearest to the catchment at -1.5
    assert list(weather.precip.columns) == [(48.0, -1.5)]
    # the radiation is on its own grid and keeps its own nearest point
    assert list(weather.solrad.columns)[0][0] == 48.0
    assert list(weather.solrad.columns)[0][1] == pytest.approx(-1.6)


def test_nearest_column_wraps_longitudes():
    data = pd.DataFrame(
        np.zeros((3, 2)),
        index=pd.DatetimeIndex(["2020-01-01"] * 3),
        columns=pd.MultiIndex.from_tuples([(48.0, 0.0), (48.0, 358.5)], names=["lat_dd", "lon_dd"]),
    )
    # 358.5 is -1.5 once wrapped, so it is the column nearest to -1.5
    assert weather_mod.nearest_column(data, 48.0, -1.5) == data.columns[1]


# -- the readers on a short HELP output kept as text (point 3) ------------------------------

HELP_OUT = """\
                                    LAYER  1
                                    --------
            THICKNESS                   =    100.00   CM
            INITIAL SOIL WATER CONTENT  =      0.2000 VOL/VOL
                                     DAILY OUTPUT FOR YEAR 2020
  ---  -  -  ----- ------ ------ ------- --------- --------- ---------
{day1}
{day2}
{day3}
                      MONTHLY TOTALS (MM) FOR YEAR 2020
 PRECIPITATION                   30.000   0.000   0.000   0.000   0.000   0.000   0.000   0.000   0.000   0.000   0.000   0.000
 RUNOFF                            3.000   0.000   0.000   0.000   0.000   0.000   0.000   0.000   0.000   0.000   0.000   0.000
 EVAPOTRANSPIRATION               6.000   0.000   0.000   0.000   0.000   0.000   0.000   0.000   0.000   0.000   0.000   0.000
 LAT. DRAINAGE IN LAYER  1        0.000   0.000   0.000   0.000   0.000   0.000   0.000   0.000   0.000   0.000   0.000   0.000
 PERCOLATION THROUGH LAYER  1    12.000   0.000   0.000   0.000   0.000   0.000   0.000   0.000   0.000   0.000   0.000   0.000
 ******************************************************************************************************************************
                    FINAL WATER STORAGE AT END OF YEAR 2020
                       1           20.9000         0.2090
                   SNOW WATER       0.000
"""


def _daily_row(
    day: int,
    rain: float,
    runoff: float,
    et: float,
    leak: float,
    drain: float = 0.0,
    drain2: float | None = None,
    leak2: float | None = None,
) -> str:
    # The fixed columns the reader slices: day [2:5], rain [13:19], runoff [19:26],
    # et [26:33], ezone [33:41], then one HEAD, DRAIN, LEAK block of three columns
    # per draining subprofile.
    tail = f"{0.002:>10.4f}{drain:>10.4f}{leak:>10.4f}"
    if drain2 is not None:
        tail += f"{0.001:>10.4f}{drain2:>10.4f}{(leak2 if leak2 is not None else leak):>10.4f}"
    return f"{'':2}{day:>3}{'':8}{rain:>6.1f}{runoff:>7.2f}{et:>7.2f}{0.1:>8.4f}" + tail


@pytest.fixture
def help_out(scratch: Path) -> Path:
    path = scratch / "1.OUT"
    path.write_text(
        HELP_OUT.format(
            day1=_daily_row(1, 10.0, 1.0, 2.0, 4.0),
            day2=_daily_row(2, 10.0, 1.0, 2.0, 0.0, drain=1.5, drain2=2.5, leak2=0.0),
            day3=_daily_row(3, 10.0, 1.0, 2.0, 4.0),
        )
    )
    return path


def test_read_daily_out_sums_every_drain_column(help_out: Path):
    daily = pyhelp.read_daily_out(help_out)
    assert daily["days"].tolist() == [1, 2, 3]
    assert daily["rain"].tolist() == pytest.approx([10.0, 10.0, 10.0])
    assert daily["runoff"].tolist() == pytest.approx([1.0, 1.0, 1.0])
    assert daily["et"].tolist() == pytest.approx([2.0, 2.0, 2.0])
    assert daily["leak_last"].tolist() == pytest.approx([4.0, 0.0, 4.0])  # the last subprofile
    # day 2 holds two DRAIN columns, 1.5 and 2.5 mm: the drainage is their sum
    assert daily["drain"].tolist() == pytest.approx([0.0, 4.0, 0.0])


def test_read_monthly_out(help_out: Path):
    monthly = pyhelp.read_monthly_out(help_out)
    assert monthly["years"].tolist() == [2020]
    assert monthly["precip"].shape == (1, 12)
    assert monthly["precip"][0, 0] == pytest.approx(30.0)
    assert monthly["rechg"][0, 0] == pytest.approx(12.0)
    assert monthly["subrun1"].sum() == 0.0


def test_read_storage_out(help_out: Path):
    initial, final = pyhelp.read_storage_out(help_out)
    assert initial == pytest.approx(20.0)  # 0.2 vol/vol over 100 cm
    assert final == pytest.approx(20.9)  # 20.9 cm of layer 1, no snow water


# -- the Dataset the run returns (points 4, 17, 19) ------------------------------------


def _dataset(scratch: Path, help_out: Path, with_storage: bool = True) -> xr.Dataset:
    daily = pyhelp.read_daily_out(help_out)
    time = pd.DatetimeIndex(
        [pd.Timestamp(2020, 1, 1) + pd.Timedelta(int(d) - 1, unit="D") for d in daily["days"]]
    )

    def cube(values):
        return np.array(values, dtype="float32")[:, None, None]

    ds = xr.Dataset(
        {
            "precip": (("time", "y", "x"), cube(daily["rain"])),
            "runoff": (("time", "y", "x"), cube(daily["runoff"])),
            "evapo": (("time", "y", "x"), cube(daily["et"])),
            "drainage": (("time", "y", "x"), cube(daily["drain"])),
            "recharge": (("time", "y", "x"), cube(daily["leak_last"])),
        },
        coords={"time": time, "y": [1000.0], "x": [2000.0]},
    )
    ds = ds.assign_coords(cid=(("y", "x"), np.array([["1"]], dtype="<U8")))
    if with_storage:
        ds["storage_start"] = (("y", "x"), np.array([[20.0]], dtype="float32"))
        ds["storage_end"] = (("y", "x"), np.array([[20.9]], dtype="float32"))
        ds["storage_start"].attrs["units"] = "cm"
        ds["storage_end"].attrs["units"] = "cm"
    ds.attrs["workdir"] = str(scratch)
    return ds


def test_water_balance_closes_from_the_dataset(scratch: Path, help_out: Path):
    ds = _dataset(scratch, help_out)
    balance = pyhelp.water_balance(ds)
    row = balance.loc["1"]
    assert row["precip"] == pytest.approx(30.0)
    assert row["evapo"] + row["runoff"] + row["drainage"] + row["recharge"] + row[
        "delta_storage"
    ] == (pytest.approx(30.0))
    assert row["residual"] == pytest.approx(0.0, abs=1e-5)
    assert balance.loc["area", "residual"] == pytest.approx(0.0, abs=1e-5)


def test_water_balance_refuses_a_dataset_without_storage(scratch: Path, help_out: Path):
    ds = _dataset(scratch, help_out, with_storage=False)
    with pytest.raises(DataError, match="storage_start"):
        pyhelp.water_balance(ds)


def _dataset_with_unrun_cell(scratch: Path, help_out: Path) -> xr.Dataset:
    """The one-cell Dataset of `_dataset` plus a second cell that did not run (NaN)."""
    daily = pyhelp.read_daily_out(help_out)
    time = pd.DatetimeIndex(
        [pd.Timestamp(2020, 1, 1) + pd.Timedelta(int(d) - 1, unit="D") for d in daily["days"]]
    )
    data = {}
    for var, key in (
        ("precip", "rain"),
        ("runoff", "runoff"),
        ("evapo", "et"),
        ("drainage", "drain"),
        ("recharge", "leak_last"),
    ):
        run = np.array(daily[key], dtype="float32")[:, None, None]
        data[var] = (("time", "y", "x"), np.concatenate([run, np.full_like(run, np.nan)], axis=1))
    ds = xr.Dataset(
        data,
        coords={"time": time, "y": [1000.0, 2000.0], "x": [2000.0]},
    )
    ds = ds.assign_coords(cid=(("y", "x"), np.array([["1"], [""]], dtype="<U8")))
    ds["storage_start"] = (("y", "x"), np.array([[20.0], [np.nan]], dtype="float32"))
    ds["storage_end"] = (("y", "x"), np.array([[20.9], [np.nan]], dtype="float32"))
    ds.attrs["workdir"] = str(scratch)
    ds.attrs["crs"] = "EPSG:2154"
    ds.attrs["transform"] = (25.0, 0.0, 1987.5, 0.0, -25.0, 2012.5)
    return ds


def test_monthly_and_yearly_keep_a_non_run_cell_nan(scratch: Path, help_out: Path):
    ds = _dataset_with_unrun_cell(scratch, help_out)
    yearly = pyhelp.yearly(ds)
    recharge = yearly["recharge"].isel(time=0)
    assert np.isnan(recharge.sel(y=2000.0).values).all()  # not turned into 0
    assert float(recharge.sum()) == pytest.approx(float(ds["recharge"].sum()))
    monthly = pyhelp.monthly(ds)
    assert np.isnan(monthly["recharge"].isel(time=0).sel(y=2000.0).values).all()


def test_yearly_streamflow_refuses_a_gauge_without_both_columns(scratch: Path, help_out: Path):
    ds = _dataset(scratch, help_out)
    with pytest.raises(DataError, match="qbase_obs"):
        pyhelp.yearly_streamflow(ds, gauge=pd.DataFrame({"qtot_obs": [1.0]}, index=[2020]))


def test_tfsoil_default_is_the_one_of_the_help_runner():
    assert inspect.signature(pyhelp.run).parameters["tfsoil"].default == -1.0


# -- write_recharge and the buffered domain (point 10) ---------------------------------------


def _buffered_grid(n: int = 6, pitch: float = 25.0):
    from hydromodpy.grid import Grid

    x0, y0 = 1975.0, 2025.0
    xs = x0 + pitch * (np.arange(n) + 0.5)
    ys = y0 - pitch * (np.arange(n) + 0.5)
    xe = np.append(xs - pitch / 2, xs[-1] + pitch / 2)
    ye = np.append(ys + pitch / 2, ys[0] - pitch / 2)
    xg, yg = np.meshgrid(xe, ye)
    vertices = np.column_stack([xg.ravel(), yg.ravel()])
    nx = n + 1
    cells = np.array(
        [
            [j * nx + i, j * nx + i + 1, (j + 1) * nx + i + 1, (j + 1) * nx + i]
            for j in range(n)
            for i in range(n)
        ]
    )
    centres = np.array([[x, y] for y in ys for x in xs])
    return Grid(
        vertices=vertices,
        cells=cells,
        centres=centres,
        engine="regular",
        shape=(n, n),
        crs="EPSG:2154",
    )


def _project_on_grid(path: Path, grid, start="2020-01-01", end="2020-01-02"):
    from hydromodpy.model.climate import gridded_of, grids_on_cells
    from hydromodpy.time import TimeAxis

    time = TimeAxis(
        np.datetime64(start),
        np.array([np.datetime64(end)]),
        np.array([False]),
        np.array([1]),
        np.array([1.0]),
    )
    return grids_on_cells(
        [gridded_of(xr.open_dataset(path), "recharge")], time, grid, method="nearest"
    )


def test_write_recharge_fills_the_unrun_cells_and_a_buffered_domain_reads_them(
    scratch: Path, help_out: Path
):
    ds = _dataset_with_unrun_cell(scratch, help_out)

    path = pyhelp.write_recharge(ds, scratch / "recharge.nc")
    opened = xr.open_dataset(path)
    assert set(opened.data_vars) >= {"recharge", "precip", "runoff", "evapo", "drainage"}
    assert "storage_start" not in opened  # the balance stays in the Dataset, not in the file
    assert int(np.isnan(opened["recharge"].values).sum()) == 0  # every cell holds a value
    assert opened["recharge"].attrs["units"] == "mm/day"
    assert opened["recharge"].attrs["nodata"] == "nan"
    assert opened.attrs["crs"] == "EPSG:2154"
    # the filled cell takes the series of the nearest cell that ran
    assert np.array_equal(
        opened["recharge"].sel(y=2000.0).values, opened["recharge"].sel(y=1000.0).values
    )

    # the library reads the file on a domain buffered around the grid, with no nodata
    out = _project_on_grid(path, _buffered_grid())
    assert np.isfinite(out).all()

    # without the fill, the same domain is refused with the nodata error
    path_none = pyhelp.write_recharge(ds, scratch / "recharge_none.nc", fill="none")
    with pytest.raises(DataError, match="E209"):
        _project_on_grid(path_none, _buffered_grid())
    with pytest.raises(DataError, match="fill"):
        pyhelp.write_recharge(ds, scratch / "recharge_bad.nc", fill="zero")


# -- the grid from a DEM (point 16) ---------------------------------------------------------


def test_cells_from_dem_and_catchment(scratch: Path):
    import geopandas as gpd
    import rasterio
    from rasterio.transform import from_origin
    from shapely.geometry import box

    dem = scratch / "dem.tif"
    transform = from_origin(1000.0, 3000.0, 25.0, 25.0)
    with rasterio.open(
        dem,
        "w",
        driver="GTiff",
        width=4,
        height=4,
        count=1,
        dtype="float32",
        crs="EPSG:2154",
        transform=transform,
    ) as dst:
        dst.write(np.zeros((1, 4, 4), dtype="float32"))
    catchment = scratch / "catchment.gpkg"
    gpd.GeoDataFrame(geometry=[box(1000.0, 2950.0, 1050.0, 3000.0)], crs="EPSG:2154").to_file(
        catchment
    )

    soil = pyhelp.Soil(
        CN=55.0, LAI=2.4, layers=(pyhelp.Layer(), pyhelp.Layer(lay_type=2, thick=200.0))
    )
    grid = pyhelp.cells(dem, catchment, soil)
    assert len(grid) == 4  # the 2 x 2 pixels inside the polygon
    assert list(grid.columns[:7]) == ["cid", "lat_dd", "lon_dd", "x", "y", "run", "context"]
    assert grid["nlayer"].tolist() == [2, 2, 2, 2]
    assert grid["lay_type2"].tolist() == [2, 2, 2, 2]
    assert grid.attrs["crs"] == "EPSG:2154"
    assert (grid["x"] == [1012.5, 1037.5, 1012.5, 1037.5]).all()

    whole = pyhelp.cells(dem, None, soil)
    assert len(whole) == 16

    # a surface water cell is never run in HELP
    water = pyhelp.cells(dem, catchment, soil, run=1, context=0)
    assert water["run"].tolist() == [0, 0, 0, 0]
    assert water["context"].tolist() == [0, 0, 0, 0]


# -- the refusals of run before any start (points 5, 8, 13, 14, 15) -------------------------


def _csv_weather(scratch: Path) -> pyhelp.Weather:
    _weather_csv(scratch / "precip.csv", np.full(366, 3.0))
    _weather_csv(scratch / "airtemp.csv", np.full(366, 8.0), "{:.3f}")
    _weather_csv(scratch / "solrad.csv", np.full(366, 11.0))
    return pyhelp.weather_from_csv(
        scratch / "precip.csv", scratch / "airtemp.csv", scratch / "solrad.csv"
    )


def test_run_refuses_bad_weather_before_any_start(scratch: Path):
    weather = _csv_weather(scratch)
    grid = _grid([_grid_row()])
    gap = pd.DatetimeIndex(ONE_YEAR).append(pd.date_range("2022-01-01", "2022-12-31", freq="D"))
    cols = pd.MultiIndex.from_tuples([(48.0, -1.5)], names=["lat_dd", "lon_dd"])
    w_gap = pyhelp.Weather(
        pd.DataFrame(np.full((len(gap), 1), 3.0), index=gap, columns=cols),
        pd.DataFrame(np.full((len(gap), 1), 8.0), index=gap, columns=cols),
        pd.DataFrame(np.full((len(gap), 1), 11.0), index=gap, columns=cols),
    )
    with pytest.raises(DataError, match="misses 2021-01-01"):
        pyhelp.run(grid, w_gap, scratch / "gap", processes=1)
    w_nan = _weather(scratch)
    w_nan.airtemp.iloc[10, 0] = np.nan
    with pytest.raises(DataError, match="NaN on 2020-01-11"):
        pyhelp.run(grid, w_nan, scratch / "nan", processes=1)
    assert not (scratch / "gap").exists()  # refused before any file was written


def test_run_refuses_non_ascii_and_too_long_paths(scratch: Path):
    weather = _csv_weather(scratch)
    grid = _grid([_grid_row()])
    with pytest.raises(DataError, match="not ASCII"):
        pyhelp.run(grid, weather, scratch / "étude", processes=1)
    deep = scratch / ("p" * 80) / ("p" * 80) / ("p" * 80)
    with pytest.raises(DataError, match="at most 260"):
        pyhelp.run(grid, weather, deep, processes=1)


def test_run_refuses_bad_grid_inputs(scratch: Path):
    weather = _csv_weather(scratch)
    with pytest.raises(DataError, match="CN = 165"):
        pyhelp.run(_grid([_grid_row()]), weather, scratch / "cn", processes=1, sf_cn=3.0)
    with pytest.raises(DataError, match="surface water"):
        pyhelp.run(_grid([_grid_row(context=0, run=1)]), weather, scratch / "ctx", processes=1)
    with pytest.raises(DataError, match="no column LAI"):
        row = _grid_row()
        grid = pd.DataFrame([row]).drop(columns="LAI")
        grid.attrs["crs"] = "EPSG:2154"
        pyhelp.run(grid, weather, scratch / "col", processes=1)
    with pytest.raises(DataError, match="cell 1 is on several rows"):
        twice = _grid([_grid_row(), _grid_row(x=99.0)])
        pyhelp.run(twice, weather, scratch / "twice", processes=1)
    with pytest.raises(DataError, match="processes"):
        pyhelp.run(_grid([_grid_row()]), weather, scratch / "proc", processes=0)


# -- the runs of the Fortran, skipped when the binary is absent (points 3, 4, 5, 6, 10, 19) --


@needs_binary
def test_run_one_cell(scratch: Path):
    weather = _csv_weather(scratch)
    grid = _grid([_grid_row()])
    daily = pyhelp.run(grid, weather, scratch / "work", processes=1)

    assert daily.sizes == {"time": 366, "y": 1, "x": 1}
    assert set(daily.data_vars) == {
        "precip",
        "runoff",
        "evapo",
        "drainage",
        "recharge",
        "storage_start",
        "storage_end",
    }
    assert float(daily["precip"].sum()) == pytest.approx(3.0 * 366, rel=1e-5)
    assert float(daily["recharge"].sum()) > 0.0
    assert daily["recharge"].attrs["units"] == "mm/day"
    assert np.isfinite(daily["storage_start"].values).all()

    balance = pyhelp.water_balance(daily)
    assert abs(balance.loc["1", "residual"]) < 1.0  # the printed digits of the .OUT file

    stream = pyhelp.yearly_streamflow(daily, grid, weather)
    assert stream.index.tolist() == [2020]
    assert stream["qtot_sim"].iloc[0] > 0.0

    path = pyhelp.write_recharge(daily, scratch / "recharge.nc")
    opened = xr.open_dataset(path)
    assert "recharge" in opened.data_vars
    assert opened["recharge"].attrs["units"] == "mm/day"
    assert opened["recharge"].attrs["nodata"] == "nan"
    assert opened.attrs["crs"] == "EPSG:2154"
    assert opened["recharge"].shape == (366, 1, 1)
    figure = pyhelp.plot_yearly_streamflow(stream, scratch / "streamflow.png")
    assert type(figure).__name__ == "Figure"
    assert (scratch / "streamflow.png").is_file()


@needs_binary
def test_run_sums_the_drains_of_all_layers(scratch: Path):
    weather = _csv_weather(scratch)
    layers = (
        pyhelp.Layer(lay_type=1, thick=50.0, ksat=1e-2),
        pyhelp.Layer(lay_type=2, thick=30.0, ksat=1.0, dist_dr=500.0, slope=20.0),
        pyhelp.Layer(lay_type=3, thick=50.0, ksat=1e-4, poro=0.43, fc=0.37, wp=0.25),
        pyhelp.Layer(lay_type=2, thick=30.0, ksat=1.0, dist_dr=500.0, slope=20.0),
        pyhelp.Layer(lay_type=3, thick=50.0, ksat=1e-7, poro=0.43, fc=0.37, wp=0.25),
    )
    row = dict(_grid_row())
    row.update(pyhelp.Soil(layers=layers).as_columns())
    grid = _grid([pd.Series(row)])
    daily = pyhelp.run(grid, weather, scratch / "drains", processes=1)
    out = scratch / "drains/help_input_files/.temp/1.OUT"
    monthly = pyhelp.read_monthly_out(out)
    expected = float(monthly["subrun1"].sum() + monthly["subrun2"].sum())
    assert float(daily["drainage"].sum()) == pytest.approx(expected, rel=2e-3)
    assert float(daily["drainage"].sum()) > 100.0  # the second drain layer is counted
    balance = pyhelp.water_balance(daily)
    assert abs(balance.loc["1", "residual"]) < 1.0


@needs_binary
def test_run_in_worker_processes_names_a_dead_cell_and_leaves_the_parent_alive(scratch: Path):
    weather = _csv_weather(scratch)
    grid = _grid([_grid_row()])
    paths = simulate.write_input_files(grid, weather, scratch / "death")
    files = paths["1"]
    lines = files[0].read_text().splitlines(keepends=True)
    files[0].write_text("".join(lines[:10]))  # the Fortran hits the end of the D4
    cells = {"1": (*files, 1, 1, 0, 0, 2, 1, 30.2)}
    with pytest.raises(SolverError, match="cell 1 stopped in its worker process"):
        simulate._run_cells(cells, scratch / "death", 1)
    # the parent process is alive and a later run is unaffected
    daily = pyhelp.run(grid, weather, scratch / "after", processes=1)
    assert float(daily["recharge"].sum()) > 0.0


@needs_binary
def test_a_grid_read_back_from_a_csv_runs(scratch: Path):
    weather = _csv_weather(scratch)
    grid = _grid([_grid_row()]).assign(cid=1.0)  # a number, as pandas reads it
    daily = pyhelp.run(grid, weather, scratch / "number", processes=1)
    assert float(daily["recharge"].sum()) > 0.0 and "1" in daily["cid"].values


@needs_binary
def test_a_script_without_a_guard_is_told_so(scratch: Path):
    cells = {"1": ()}
    script = scratch / "bare.py"
    script.write_text(
        "from pathlib import Path\nfrom hydromodpy_annex.pyhelp import simulate\n"
        f"simulate._run_cells({cells!r}, Path('.'), 1)\n"
    )
    done = subprocess.run(
        [sys.executable, str(script)], capture_output=True, text=True, cwd=scratch
    )
    assert "HMPY.E001" in done.stderr and "__name__" in done.stderr


@needs_binary
def test_runs_are_identical_and_not_contaminated(scratch: Path):
    weather = _csv_weather(scratch)
    grid = _grid([_grid_row()])
    first = pyhelp.run(grid, weather, scratch / "a", processes=1)
    pyhelp.run(_grid([_grid_row(CN=90.0, ksat1=1e-7)]), weather, scratch / "b", processes=1)
    again = pyhelp.run(grid, weather, scratch / "c", processes=1)
    assert np.array_equal(first["recharge"].values, again["recharge"].values)
    # the first Dataset still closes its balance after the second run in another workdir
    assert abs(pyhelp.water_balance(first).loc["1", "residual"]) < 1.0


@needs_binary
def test_run_sorts_the_y_axis_and_counts_a_non_run_cell_once(scratch: Path):
    weather = _csv_weather(scratch)
    rows = [_grid_row(), _grid_row(cid="2", y=2050.0), _grid_row(cid="3", y=2025.0, run=0)]
    grid = _grid(rows)
    daily = pyhelp.run(grid, weather, scratch / "sort", processes=3)
    assert daily["y"].values.tolist() == [1000.0, 2025.0, 2050.0]  # sorted, not the row order
    yearly_flux = pyhelp.yearly(daily)
    recharge = yearly_flux["recharge"].isel(time=0)
    assert np.isnan(recharge.sel(y=2025.0).values).all()  # the cell that did not run
    n_run = int(np.count_nonzero(~np.isnan(recharge.values)))
    assert n_run == 2  # not the whole box
    stream = pyhelp.yearly_streamflow(daily, grid, weather)
    assert stream["qtot_sim"].iloc[0] > 0.0


@needs_binary
def test_write_recharge_on_a_run_over_a_buffered_domain(scratch: Path):
    import geopandas as gpd
    import rasterio
    from rasterio.transform import from_origin
    from shapely.geometry import box

    weather = _csv_weather(scratch)
    dem = scratch / "dem.tif"
    with rasterio.open(
        dem,
        "w",
        driver="GTiff",
        width=4,
        height=4,
        count=1,
        dtype="float32",
        crs="EPSG:2154",
        transform=from_origin(1000.0, 3000.0, 25.0, 25.0),
    ) as dst:
        dst.write(np.zeros((1, 4, 4), dtype="float32"))
    catchment = scratch / "catchment.gpkg"
    gpd.GeoDataFrame(geometry=[box(1000.0, 2950.0, 1050.0, 3000.0)], crs="EPSG:2154").to_file(
        catchment
    )
    grid = pyhelp.cells(dem, None, pyhelp.Soil())  # the whole DEM
    inside = grid["x"].isin([1012.5, 1037.5]) & grid["y"].isin([2962.5, 2987.5])
    grid.loc[~inside, "run"] = 0  # only the catchment cells run
    daily = pyhelp.run(grid, weather, scratch / "work", processes=4)
    assert int(np.isnan(daily["recharge"].values).sum()) > 0  # the unrun cells are NaN
    path = pyhelp.write_recharge(daily, scratch / "recharge.nc")
    opened = xr.open_dataset(path)
    assert int(np.isnan(opened["recharge"].values).sum()) == 0
    # the model domain is the box buffered around the catchment: the library reads the
    # file on it without a nodata refusal
    out = _project_on_grid(path, _buffered_grid(n=6))
    assert np.isfinite(out).all()


def test_hour_accumulation_refuses_a_file_of_6_hourly_values(scratch: Path):
    root = _era5_folder(scratch, "hour")
    file = root / "precipitation" / "a.nc"
    six = xr.load_dataset(file).isel(valid_time=slice(0, None, 6))
    file.unlink()
    six.to_netcdf(file)
    with pytest.raises(DataError, match="one value every 6 h") as refused:
        pyhelp.weather_from_era5(root, accumulation="hour")
    assert refused.value.code == "E201"
