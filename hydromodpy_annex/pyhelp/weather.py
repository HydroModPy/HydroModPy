# -----------------------------------------------------------------------------
# Copyright © PyHelp Project Contributors
# https://github.com/cgq-qgc/pyhelp
#
# This file is part of PyHELP.
# Licensed under the terms of the MIT License.
# -----------------------------------------------------------------------------

"""The daily weather of the cells: from CSV files, from ERA5 NetCDF, to the HELP files.

HELP reads three daily weather files per cell: D4 the total precipitation in mm, D7 the
mean air temperature in degrees Celsius and D13 the global solar radiation in MJ/m2/day.
`weather_from_csv` reads the three PyHELP-format CSVs (a latitude line, a longitude
line, a blank line, then one row per day), `weather_from_era5` extracts the same three
series from a folder of ERA5 NetCDF files. `Weather` holds the three series as
DataFrames indexed by date with one (lat_dd, lon_dd) column per data point, and
`write_weather_files` writes the D4, D7 and D13 of one set of data points in the
fixed-width format of the HELP READIN subroutine.

Every series must hold one finite value per day of whole consecutive years: a NaN,
a missing day or a missing year is refused with the first bad date. The ERA5 hourly
fields are read as what they are, accumulated since the start of the day (ERA5-Land)
or over the hour ending at each stamp (ERA5 single levels); `weather_from_era5` takes
that as an argument, reads it from an attribute of the file, or refuses.
"""

from __future__ import annotations

import calendar
import csv
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

from hydromodpy.errors import DataError, NotFoundError

# The ERA5 folder of each weather variable, and the variable it holds.
ERA5_FOLDER_VARS = {"precipitation": "tp", "temperature": "t2m", "radiation": "ssrd"}
# The conversion of the ERA5 units to the HELP ones, per variable folder.
ERA5_UNIT_TO_HELP = {"precipitation": 1000.0, "temperature": -273.15, "radiation": 1e-6}
# How the hourly accumulated fields of an ERA5 file are accumulated, by the value of
# an `accumulation` attribute of the file: since the start of the day, or over the
# hour ending at each stamp.
ACCUMULATION_ATTR = {
    "since_start_of_day": "day",
    "start_of_day": "day",
    "day": "day",
    "over_the_hour": "hour",
    "previous_hour": "hour",
    "hour": "hour",
    "per_hour": "hour",
}
ACCUMULATIONS = ("day", "hour")
"""The two ways the hourly accumulated ERA5 fields are read, "day" or "hour"."""


@dataclass(frozen=True)
class Weather:
    """The three daily weather series, one column per (lat_dd, lon_dd) data point.

    precip is in mm/day, airtemp in degrees Celsius, solrad in MJ/m2/day. The index of
    each DataFrame is the date, and the three indexes are the same complete years.
    """

    precip: pd.DataFrame
    airtemp: pd.DataFrame
    solrad: pd.DataFrame


def _read_pyhelp_csv(filename: str | Path) -> pd.DataFrame:
    """Read one PyHELP weather CSV: a latitude line, a longitude line, then the days."""
    path = Path(filename)
    if not path.is_file():
        raise NotFoundError(
            f"the weather file {path} is not a file: give the path of a PyHELP CSV",
            code="E211",
        )
    with Path(path).open() as csvfile:
        reader = list(csv.reader(csvfile, delimiter=","))

    latitudes = None
    longitudes = None
    for i, line in enumerate(reader):  # `i` is reused below as skiprows
        if not line or not line[0]:
            continue
        if line[0].lower().strip().startswith("lat"):
            latitudes = np.array(line[1:]).astype("float")
        elif line[0].lower().strip().startswith("lon"):
            longitudes = np.array(line[1:]).astype("float")
        elif latitudes is not None and longitudes is not None:
            break
    if latitudes is None or longitudes is None:
        raise DataError(
            f"{path.name} holds no Latitude and Longitude lines above the data: write them "
            "as in a PyHELP weather CSV",
            code="E201",
        )
    if len(latitudes) != len(longitudes):
        raise DataError(
            f"{path.name} holds {len(latitudes)} latitudes and {len(longitudes)} longitudes: "
            "give one longitude per latitude",
            code="E201",
        )

    try:
        dataf = pd.read_csv(
            path,
            header=None,
            index_col=[0],
            skiprows=i,
            skip_blank_lines=False,
            parse_dates=True,
            dayfirst=True,
        )
    except ValueError as exc:
        raise DataError(
            f"{path.name} holds a first column that is not dd/mm/yyyy dates ({exc}): write one "
            "date per day in the first column",
            code="E201",
        ) from exc
    if not isinstance(dataf.index, pd.DatetimeIndex):
        first = dataf.index[0] if len(dataf.index) else None
        raise DataError(
            f"{path.name} holds {first!r} where a dd/mm/yyyy date is expected: write one "
            "date per day in the first column",
            code="E201",
        )
    dataf.index.name = "date"
    dataf.columns = pd.MultiIndex.from_tuples(
        [(lat, lon) for lat, lon in zip(latitudes, longitudes, strict=True)],
        names=["lat_dd", "lon_dd"],
    )
    return dataf


def _check_series(data: pd.DataFrame, label: str) -> None:
    """Refuse a series that is not one finite value per day of whole consecutive years."""
    index = data.index
    years = index.year
    for year in np.unique(years):
        ndays = int(np.sum(years == year))
        whole = pd.date_range(f"{year}-01-01", f"{year}-12-31", freq="D")
        if ndays != len(whole):
            lost = whole.difference(index)
            first = f", the first missing day is {lost[0]:%Y-%m-%d}" if len(lost) else ""
            raise DataError(
                f"the {label} of year {year} holds {ndays} daily values, a complete year "
                f"holds {len(whole)}{first}: fill the year or cut it",
                code="E201",
            )
    expected = pd.date_range(index.min(), index.max(), freq="D")
    if not index.equals(expected):
        duplicated = index[index.duplicated()]
        if len(duplicated):
            bad = duplicated[0]
            problem = f"holds {bad.date()} twice"
        else:
            missing = expected[~expected.isin(index)]
            if len(missing):
                bad = missing[0]
                problem = f"misses {bad.date()}"
            else:
                bad = next(d for d, e in zip(index, expected, strict=False) if d != e)
                problem = f"is not one row per day at {bad.date()}"
        raise DataError(
            f"the {label} {problem}: give every day from {index.min().date()} to "
            f"{index.max().date()}, one row per day",
            code="E201",
        )
    has_nan = data.isna().any(axis=1)
    if has_nan.any():
        bad = index[has_nan][0]
        raise DataError(
            f"the {label} holds a NaN on {bad.date()}: fill the day or cut the period",
            code="E201",
        )


def check_weather(weather: Weather) -> None:
    """Refuse incomplete years, NaN values and the three series on different dates."""
    names = {"precip": "precipitation", "airtemp": "air temperature", "solrad": "solar radiation"}
    for name, label in names.items():
        _check_series(getattr(weather, name), label)
    series = [weather.precip, weather.airtemp, weather.solrad]
    for first, second in ((series[0], series[1]), (series[0], series[2])):
        n = min(len(first.index), len(second.index))
        common = first.index[:n] == second.index[:n]
        if len(first.index) != len(second.index) or not common.all():
            bad = int(np.flatnonzero(~common)[0]) if (~common).any() else n
            left = first.index[min(bad, len(first.index) - 1)].date()
            right = second.index[min(bad, len(second.index) - 1)].date()
            raise DataError(
                f"the precipitation and the other weather series are not on the same dates: "
                f"first difference {left} against {right}, give three series of the same period",
                code="E201",
            )


def weather_from_csv(precip: str | Path, airtemp: str | Path, solrad: str | Path) -> Weather:
    """Read the three PyHELP weather CSVs (D4, D7, D13 sources) into one `Weather`."""
    weather = Weather(
        precip=_read_pyhelp_csv(precip),
        airtemp=_read_pyhelp_csv(airtemp),
        solrad=_read_pyhelp_csv(solrad),
    )
    check_weather(weather)
    return weather


def _wrap_lon(lon: np.ndarray) -> np.ndarray:
    """Bring longitudes to -180..180, so 358.5 and -1.5 are neighbours."""
    return (np.asarray(lon, dtype=float) + 180.0) % 360.0 - 180.0


def _era5_accumulation(ds, var: str) -> str | None:
    """The accumulation an attribute of the file states for *var*, if it states one."""
    for attrs in (ds[var].attrs, ds.attrs):
        value = attrs.get("accumulation")
        if isinstance(value, str) and value.strip().lower() in ACCUMULATION_ATTR:
            return ACCUMULATION_ATTR[value.strip().lower()]
    return None


def _era5_daily_series(folder: Path, accumulation: str) -> pd.DataFrame:
    """The daily series of one ERA5 variable folder, one column per grid point.

    The hourly value at a stamp covers the hour ending at that stamp, so each value is
    restamped at the start of its hour before the daily sum, and the first hour of a
    day is never lost. With `accumulation="day"` the field is accumulated since the
    start of the day (ERA5-Land): the increment of an hour is the difference of the
    field, or the value itself at the first stamp of a day.
    The instantaneous fields (t2m) are averaged. Longitudes are brought to -180..180.
    """
    import xarray as xr

    files = sorted(folder.rglob("*.nc"))
    if not files:
        raise NotFoundError(
            f"no NetCDF file under {folder}: give the folder of one ERA5 variable",
            code="E211",
        )
    ds = xr.open_mfdataset([str(f) for f in files], combine="by_coords")
    if "valid_time" not in ds.dims and "time" in ds.dims:
        ds = ds.rename({"time": "valid_time"})
    var = next(iter(ds.data_vars))
    da = ds[var]
    first_day = da["valid_time"].values[0].astype("datetime64[D]")
    # Each hourly value at a stamp covers the hour ending at that stamp: restamp it at
    # the start of its hour, so the daily sum holds the 24 hours of each day and the
    # first hour of a day is never lost. The hour before the first stamp belongs to
    # the day before the period and is dropped.
    da = da.assign_coords(valid_time=da["valid_time"] - np.timedelta64(1, "h"))
    if var == "t2m":
        hourly = da
        daily = da.resample(valid_time="1D").mean()
    else:
        if accumulation == "day":
            # the first value of a day is what fell since its start, however much fell the day before
            day = da["valid_time"].dt.floor("D")
            started = day != day.shift(valid_time=1)
            hourly = xr.where(started, da, da - da.shift(valid_time=1)).rename(var)
        else:
            step = np.median(np.diff(da["valid_time"].values)) / np.timedelta64(1, "h")
            if step != 1.0:  # each value holds one hour, a day would sum a few of its 24
                raise DataError(
                    f"{folder} holds one value every {step:g} h and accumulation='hour' gives the "
                    "fall of one hour per value: download the 24 hours of each day",
                    code="E201",
                )
            hourly = da
        daily = hourly.resample(valid_time="1D").sum()
    # a missing hour is no dry hour: its day is unknown, and the check of the weather refuses it. The
    # last day of a file that stops at 23:00 lacks its last hour only.
    stamps = da["valid_time"].values
    full = np.timedelta64(1, "D") // np.median(np.diff(stamps))
    held = hourly.resample(valid_time="1D").count()
    wanted = xr.full_like(held["valid_time"], full, dtype=int)
    wanted[-1] = full - 1
    daily = daily.where(held >= wanted).sel(valid_time=slice(first_day, None))
    df = daily.to_dataframe().reset_index()
    df["valid_time"] = pd.to_datetime(df["valid_time"])
    df = df.sort_values("valid_time")
    lat_name = next(n for n in ("latitude", "lat") if n in df.columns)
    lon_name = next(n for n in ("longitude", "lon") if n in df.columns)
    df = df.pivot_table(index="valid_time", columns=[lat_name, lon_name], values=var)
    lats = df.columns.get_level_values(0).to_numpy(dtype=float)
    lons = _wrap_lon(df.columns.get_level_values(1).to_numpy(dtype=float))
    df.columns = pd.MultiIndex.from_tuples(
        [(float(a), float(b)) for a, b in zip(lats, lons, strict=True)],
        names=["lat_dd", "lon_dd"],
    )
    df.index.name = "date"
    return df


def weather_from_era5(
    folder: str | Path,
    catchment: str | Path | None = None,
    *,
    accumulation: str | None = None,
) -> Weather:
    """Extract the weather from a folder of ERA5 NetCDF files.

    The folder holds one subfolder per variable, `precipitation`, `temperature` and
    `radiation`, each with the NetCDF files of the period (any nesting, read in sorted
    order). The units are converted to the HELP ones: m to mm for precipitation, K to
    degrees Celsius for temperature, J/m2 to MJ/m2 for radiation. With *catchment*
    (a vector file), only the grid point nearest to its centroid is kept, per variable
    on its own grid. *accumulation* says how the hourly accumulated fields are read:
    "day" for ERA5-Land (accumulated since the start of the day) or "hour" for ERA5
    single levels (accumulated over the hour ending at each stamp); when it is None,
    an `accumulation` attribute of a file decides, and without either the call is
    refused rather than guessed. Give the files from 00:00 of the first day to 00:00
    of the day after the last one, so the last day holds its 24 hours. A day with a missing hour
    is refused. A point that never has a value (ERA5-Land over the sea) is left out.
    """
    import geopandas as gpd

    if accumulation is not None and accumulation not in ACCUMULATIONS:
        raise DataError(
            f"accumulation = {accumulation!r} is unknown: give 'day' (ERA5-Land, accumulated "
            "since the start of the day) or 'hour' (ERA5 single levels, accumulated over the "
            "hour ending at each stamp)",
            code="E201",
        )
    folder = Path(folder)
    if not folder.is_dir():
        raise NotFoundError(f"the ERA5 folder {folder} is not a folder", code="E211")
    declared = set()
    for name in ERA5_FOLDER_VARS:
        var_folder = folder / name
        files = sorted(var_folder.rglob("*.nc")) if var_folder.is_dir() else []
        if files:
            import xarray as xr

            with xr.open_dataset(files[0]) as first:
                attr = _era5_accumulation(first, next(iter(first.data_vars)))
            if attr is not None:
                declared.add((attr, files[0].name))
    if len({acc for acc, _ in declared}) > 1:
        raise DataError(
            f"the ERA5 files declare different accumulations {sorted(declared)}: give the "
            "files of one dataset, or pass accumulation to say which one it is",
            code="E201",
        )
    attr = declared.pop()[0] if declared else None
    if accumulation is not None and attr is not None and attr != accumulation:
        raise DataError(
            f"accumulation={accumulation!r} but the files declare accumulation={attr!r}: "
            "give the one of the files",
            code="E201",
        )
    chosen = accumulation or attr
    if chosen is None:
        raise DataError(
            f"the ERA5 files under {folder} do not say how their hourly fields are "
            "accumulated: pass accumulation='day' (ERA5-Land, accumulated since the start of "
            "the day) or accumulation='hour' (ERA5 single levels, accumulated over the "
            "hour ending at each stamp), or write an accumulation attribute in the files",
            code="E201",
        )
    series = {}
    for name in ERA5_FOLDER_VARS:
        df = _era5_daily_series(folder / name, chosen)
        df = df * ERA5_UNIT_TO_HELP[name] if name != "temperature" else df + ERA5_UNIT_TO_HELP[name]
        series[name] = df
    if catchment is not None:
        catchment = Path(catchment)
        if not catchment.is_file():
            raise NotFoundError(
                f"the catchment {catchment} is not a file: give a GeoPackage or a shapefile",
                code="E211",
            )
        polygon = gpd.read_file(catchment).to_crs(4326)
        centroid = polygon.union_all().centroid
        for name, df in series.items():
            dist = _distance_to((centroid.x, centroid.y), df.columns)
            series[name] = df.iloc[:, [int(np.argmin(dist))]]
    weather = Weather(
        precip=series["precipitation"], airtemp=series["temperature"], solrad=series["radiation"]
    )
    check_weather(weather)
    return weather


def _distance_to(point: tuple[float, float], columns: pd.MultiIndex) -> np.ndarray:
    """The equirectangular distance in metres from one lon/lat to every weather column."""
    lat0, lon0 = np.radians(point[1]), np.radians(_wrap_lon(point[0]))
    lats = np.radians(columns.get_level_values("lat_dd").to_numpy(dtype=float))
    lons = np.radians(_wrap_lon(columns.get_level_values("lon_dd").to_numpy(dtype=float)))
    x = (lons - lon0) * np.cos(0.5 * (lats + lat0))
    y = lats - lat0
    earth_radius_m = 6371000.0
    return earth_radius_m * np.sqrt(x * x + y * y)


def nearest_column(data: pd.DataFrame, lat_dd: float, lon_dd: float) -> tuple[float, float]:
    """The (lat_dd, lon_dd) column of one series nearest to a cell, by equirectangular distance."""
    dist = _distance_to((lon_dd, lat_dd), data.columns)
    return tuple(data.columns[int(np.argmin(dist))])  # type: ignore[return-value]


def _format_header(itype: int, iunits: int, city: str, lat: float | None) -> list[list[str]]:
    """The header of a HELP weather file, in the format of the READIN subroutine."""
    header = [
        [f"{itype:>2}"],  # 3: the data were entered by the user
        [f"{iunits:>2}"],  # 2: SI units
        [f"{city[:40]:<40}"],
    ]
    # The latitude is read only with the solar radiation.
    header.append([f"{lat:>6.2f}"] if lat is not None else [])
    return header


def _format_timeseries(
    years: np.ndarray, data: np.ndarray, year_format: str, data_format: str
) -> list[list[str]]:
    """The daily values of every complete year, as 37 rows of 10 values."""
    lines = []
    for year in np.unique(years):
        indexes = np.where(years == year)[0]
        days_in_year = 366 if calendar.isleap(int(year)) else 365
        if len(indexes) != days_in_year:
            raise DataError(
                f"the weather of year {year} holds {len(indexes)} days, "
                f"a complete year holds {days_in_year}: fill the year or cut it",
                code="E201",
            )
        year_data = data[indexes]
        year_data = np.hstack([year_data, np.zeros(10 - len(year_data) % 10)])
        for row in year_data.reshape(37, 10):
            line = year_format.format(year)
            for value in row:
                line += data_format.format(value)
            lines.append([line])
    return lines


def _write_lines(filename: Path, lines: list[list[str]]) -> None:
    """Write one formatted string per line, the fixed-width layout HELP reads."""
    with Path(filename).open("w", encoding="utf-8", newline="") as fh:
        for row in lines:
            fh.write("\n" if not row else str(row[0]) + "\n")


# The weather series each HELP weather file extension is written from.
EXT_SERIES = {"D4": "precip", "D7": "airtemp", "D13": "solrad"}


def write_weather_files(
    weather: Weather, folder: str | Path, points: dict[str, tuple[float, float]]
) -> dict[str, Path]:
    """Write the D4, D7 and D13 HELP files of one set of weather points into *folder*.

    `points` maps each extension to the (lat_dd, lon_dd) column of the matching series
    to write. Each file is named by the rank of that column in its series, so two
    distinct points never share a file however close their coordinates are. Returns
    the paths keyed by extension.
    """
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    years = weather.precip.index.year.to_numpy()
    city = {"D4": "precip", "D7": "airtemp", "D13": "solrad"}
    paths = {}
    for ext, point in points.items():
        data = getattr(weather, EXT_SERIES[ext])
        if point not in data.columns:
            raise DataError(
                f"the {city[ext]} series holds no column at {point}: take the points from "
                "pyhelp.nearest_column of that series",
                code="E201",
            )
        rank = data.columns.get_loc(point)
        path = folder / f"{rank:04d}.{ext}"
        lat_dd, lon_dd = point
        lat = lat_dd if ext == "D13" else None
        header = _format_header(3, 2, f"{city[ext]} at {lat_dd:3.1f} ; {lon_dd:3.1f}", lat)
        if ext == "D4":
            body = _format_timeseries(years, data[point].to_numpy(), "{0:>10}", "{0:>5.1f}")
        elif ext == "D7":
            body = _format_timeseries(years, data[point].to_numpy(), "{0:>5}", "{0:>6.1f}")
        else:
            body = _format_timeseries(years, data[point].to_numpy(), "{0:>5}", "{0:>6.2f}")
        _write_lines(path, header + body)
        paths[ext] = path
    return paths
