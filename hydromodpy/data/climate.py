"""Climate series on a grid or at stations: SIM2, Explore2, user files and URLs.

Nine variables share one reader: precipitation, etp, temperature, humidity, radiation,
wind, soil_moisture, recharge and runoff. Each has a source `sim2` (the GeoSAS EDR
cube), `file` (a folder of station chronicles, one chronicle, a NetCDF or a GeoTIFF) and
`url`. Precipitation, etp, recharge and runoff add `explore2`, a local DRIAS NetCDF.
The synthetic recharge lives in `recharge.py`.

A source reads `(spec, request, call)` and returns a `Loaded`: gridded series are
xarray Datasets in the internal unit with `crs` in the attributes, station series are
`Record`s in the internal unit.
"""

from __future__ import annotations

import math
import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Annotated, ClassVar, Literal

import numpy as np
from pydantic import Field, model_validator

from hydromodpy.call import Call
from hydromodpy.errors import DataError, NotFoundError
from hydromodpy.options import Options, expert, needs_one, rises, user

from . import http
from .chronicles import read_chronicles
from .source import (
    INTERNAL_UNIT,
    FileOptions,
    Loaded,
    Request,
    UrlOptions,
    Window,
    convert,
    source,
    url_source,
)

SIM2_CRS = "EPSG:2154"
EXPLORE2_NATIVE_CRS = "EPSG:27572"
EXPLORE2_CELL_M = 8000.0
J_CM2_TO_MJ_M2 = 0.01  # 1 J/cm2 = 1e4 J/m2 = 0.01 MJ/m2
HOURS_PER_DAY = 24.0
MONTHLY_STEP_DAYS = 2.0  # a median step of at least two days is a monthly file, not a daily one


# -- the SIM2 products ----------------------------------------------------------------------------


@dataclass(frozen=True)
class Member:
    """One Dataset of a SIM2 product: its name, the EDR parameters it sums, a scale.

    Parameters
    ----------
    variable : str
        Name of the Dataset of the product.
    parameters : tuple[str, ...]
        EDR parameters of SIM2 that are summed.
    scale : float, optional
        Factor applied to the sum.
    """

    variable: str
    parameters: tuple[str, ...]
    scale: float = 1.0


PRODUCTS: dict[str, dict[str, Member]] = {
    "pet": {"": Member("pet", ("ETP_Q",))},
    "humidity": {"": Member("humidity", ("HU_Q",))},
    "precipitation": {
        "liquid": Member("precipitation_liquid", ("PRELIQ_Q",)),
        "solid": Member("precipitation_solid", ("PRENEI_Q",)),
        "total": Member("precipitation_total", ("PRELIQ_Q", "PRENEI_Q")),
    },
    "radiation": {
        "atmospheric": Member("radiation_atmospheric", ("DLI_Q",), J_CM2_TO_MJ_M2),
        "visible": Member("radiation_visible", ("SSI_Q",), J_CM2_TO_MJ_M2),
    },
    "recharge": {"": Member("recharge", ("DRAINC_Q",))},
    "runoff": {"": Member("runoff", ("RUNC_Q",))},
    "soil_moisture": {"": Member("soil_moisture_index", ("SWI_Q",))},
    "temperature": {"": Member("temperature", ("T_Q",))},
    "wind": {"": Member("wind", ("FF_Q",))},
}
"""The nine SIM2 variables: each key of a product is a `components` value."""

DEFAULT_COMPONENTS = {"precipitation": ("total",), "radiation": ("atmospheric", "visible")}
EXPLORE2_VARIABLES = ("precipitation", "pet", "recharge", "runoff")


# -- options --------------------------------------------------------------------------------------


class Series(FileOptions):
    """What the four sources of a climate variable share."""

    components: list[str] | None = user(
        None,
        unset="the total precipitation, the two radiations, else the one part",
        examples=[["liquid", "solid"]],
        description="Parts of a SIM2 product to load: liquid, solid and total for the "
        "precipitation, atmospheric and visible for the radiation.",
    )
    nodata: float | int | str | None = user(
        None,
        unset="the code written in the file",
        examples=[-9999],
        description="Value that marks a missing cell in a NetCDF that declares none.",
    )


class NetcdfName(Options):
    """Shared by the two sources that may read a NetCDF of the user."""

    variable: str | None = user(
        None,
        unset="the name of the data kind",
        examples=["precipitation_amount"],
        description="Name of the variable to read in a NetCDF.",
    )


class FileSeries(NetcdfName, Series):
    """`source = "file"`: a folder of chronicles, one chronicle, a NetCDF or a GeoTIFF."""

    ties = (
        needs_one(
            None,
            "path",
            why="a folder with its location file and chronicles, one .csv, a .nc or a .tif",
        ),
    )

    source: Literal["file"]


class UrlSeries(NetcdfName, Series, UrlOptions):
    """`source = "url"`: the file is downloaded into the cache, then read as a file."""

    source: Literal["url"]


class Sim2Series(Series):
    """`source = "sim2"`: the SAFRAN-ISBA cube of the GeoSAS EDR service, in EPSG:2154."""

    source: Literal["sim2"]

    @model_validator(mode="after")
    def _no_path(self) -> Sim2Series:
        """The sim2 source reads no file, so it takes no path."""
        if self.path is not None:
            raise ValueError("sim2 source reads no file: drop 'path', or use source = 'file'")
        return self


class Explore2Series(Series):
    """`source = "explore2"`: a local DRIAS Explore2 NetCDF, no network."""

    ties = (needs_one(None, "path", why="a local DRIAS Explore2 NetCDF file"),)

    source: Literal["explore2"]


ClimateSeries = Annotated[
    FileSeries | UrlSeries | Sim2Series | Explore2Series, Field(discriminator="source")
]


class Section(Window):
    """`[data.<variable>]`: a window and the sources that fill the variable."""

    variable: ClassVar[str] = ""
    sources: list[ClimateSeries] = Field(
        default_factory=list,
        examples=[[{"source": "sim2"}]],
        description="Data sources of the variable. All are read, and their mean is used.",
    )

    @model_validator(mode="after")
    def _served(self) -> Section:
        """explore2 serves four variables, and components are parts that the variable has."""
        for entry in self.sources:
            if not isinstance(entry, Series):  # the synthetic source of the recharge
                continue
            if entry.source == "explore2" and self.variable not in EXPLORE2_VARIABLES:
                raise ValueError(
                    f"explore2 source does not serve [data.{self.variable}]: it serves {', '.join(EXPLORE2_VARIABLES)}"
                )
            parts = PRODUCTS.get(self.variable, {})
            if entry.components is None:
                continue
            if len(parts) < 2:
                raise ValueError(f"[data.{self.variable}] has no components")
            unknown = sorted(set(entry.components) - set(parts))
            if unknown or not entry.components:
                raise ValueError(
                    f"[data.{self.variable}] components {unknown or entry.components} unknown, write some of {sorted(parts)}"
                )
        return self


class PrecipitationData(Section):
    """[data.precipitation] the rain and the snow that fall on the area."""

    variable: ClassVar[str] = "precipitation"


class TemperatureData(Section):
    """[data.temperature] the air temperature over the area."""

    variable: ClassVar[str] = "temperature"


class HumidityData(Section):
    """[data.humidity] the humidity of the air over the area."""

    variable: ClassVar[str] = "humidity"


class RadiationData(Section):
    """[data.radiation] the radiation that reaches the ground."""

    variable: ClassVar[str] = "radiation"


class WindData(Section):
    """[data.wind] the wind speed over the area."""

    variable: ClassVar[str] = "wind"


class SoilMoistureData(Section):
    """[data.soil_moisture] the water held in the soil."""

    variable: ClassVar[str] = "soil_moisture"


class PetData(Section):
    """[data.pet] potential evapotranspiration, loaded or computed from the temperature."""

    variable: ClassVar[str] = "pet"
    formula: str | None = user(
        None,
        unset="the sources are loaded",
        examples=["oudin"],
        description="Formula that computes the potential evapotranspiration from the daily "
        "temperature, oudin or hamon.",
    )

    @model_validator(mode="after")
    def _sources_xor_formula(self) -> PetData:
        """[data.pet] takes its values from sources or from a formula, not from both."""
        if self.sources and self.formula is not None:
            raise ValueError(
                "[data.pet] takes its pet from sources or computes it with a formula: write sources, or formula = 'oudin', one of the two"
            )
        return self


class RunoffData(Section):
    """[data.runoff] the water that runs off the ground to the streams."""

    variable: ClassVar[str] = "runoff"
    station: str | None = user(
        None,
        unset="[site] gauge",
        examples=["J001401001"],
        description="Station whose chronicle this section reads in a station source.",
    )


class ClosureOptions(Options):
    """[data] closure: one factor on the recharge and the runoff, so their volume matches a gauge.

    A text names the discharge station, "gauge" for the one of [site]. The factor is then
    mean(discharge) / mean(recharge + runoff) on the common days from `start` to `end`.
    """

    shorthand = "station"
    choices = ({"factor": (), "station": ("start", "end", "fewest_days")},)
    ties = (rises("start", "end", equal=True),)

    station: str = Field(
        "gauge", description='Discharge station the volume is closed on. "gauge": [site] gauge.'
    )
    start: date | None = user(
        None,
        unset="the first day of the run",
        examples=["2010-01-01"],
        description="First day the factor is computed on.",
    )
    end: date | None = user(
        None,
        unset="the last day of the run",
        examples=["2015-12-31"],
        description="Last day the factor is computed on, included.",
    )
    factor: float | None = user(
        None,
        gt=0.0,
        allow_inf_nan=False,
        unit="-",
        unset="computed from the station",
        examples=[0.9],
        description="Factor on the recharge and the runoff written by hand. No station is read.",
    )
    fewest_days: int = expert(
        365,
        ge=1,
        unit="days",
        description="Fewest days the gauge and the recharge have in common. Under one year the "
        "water stored in the ground weighs on the factor.",
    )


# -- SIM2 -----------------------------------------------------------------------------------------


def _in_lambert(variable: str, name: str, request: Request) -> tuple[float, float, float, float]:
    """The box of the request, which a SIM2 or Explore2 call needs in EPSG:2154.

    Parameters
    ----------
    variable : str
        Name of the variable, for the message.
    name : str
        Name of the source, for the message.
    request : Request
        Request whose box must be in EPSG:2154.

    Returns
    -------
    xmin : float
        West edge in EPSG:2154, in m.
    ymin : float
        South edge, in m.
    xmax : float
        East edge, in m.
    ymax : float
        North edge, in m.

    Raises
    ------
    DataError
        When the request has no box or another CRS.
    """
    crs = (request.crs or SIM2_CRS).upper().replace(" ", "")
    if crs != SIM2_CRS or request.bbox is None:
        raise DataError(
            f"[data.{variable}] {name} is asked in {SIM2_CRS} and the request carries a box in {request.crs}. Convert the extent to {SIM2_CRS} first",
            code="E207",
        )
    return request.bbox


def _cube(request: Request, call: Call, parameters: list[str]):
    """The SIM2 cube of the request, as a NetCDF read in memory.

    Parameters
    ----------
    request : Request
        Box, period and cache folder asked.
    call : Call
        Bounds, network numbers and addresses of the request.
    parameters : list[str]
        EDR parameters to read, from `data.climate.PRODUCTS`.

    Returns
    -------
    xarray.Dataset
        Cube of SIM2, loaded in memory.

    Raises
    ------
    DataError
        When the box is not in EPSG:2154 or the service refuses.
    """
    import xarray as xr

    box = _in_lambert(request.variable, "sim2", request)
    params = {
        "bbox": ",".join(str(v) for v in box),
        "crs": SIM2_CRS,
        "parameter-name": ",".join(parameters),
        "f": "Netcdf4",
        "datetime": f"{request.start:%Y-%m-%d}/{request.end:%Y-%m-%d}",
    }
    network = http.network_of(call)
    url = network.addresses.sim2
    resp = http.get(call, url, params, timeout=network.climate_time_limit)
    if resp.status_code >= 400:
        raise DataError(
            f"SIM2 EDR API error {resp.status_code} for {url}: {resp.text[:200]}. Check the box and the period",
            code="E204",
        )
    request.folder.mkdir(parents=True, exist_ok=True)
    part = request.folder / f".sim2.{os.getpid()}.part"
    try:
        part.write_bytes(resp.content)
        with xr.open_dataset(part) as opened:
            return opened.load()
    finally:
        part.unlink(missing_ok=True)


def _sim2_member(variable: str, member: Member) -> Callable:
    """Make the cached source of one Dataset of a SIM2 product.

    The cube is asked as NetCDF, whose axis names name the dimensions.

    Parameters
    ----------
    variable : str
        Climate variable of the product.
    member : Member
        Dataset of the product, from `data.climate.PRODUCTS`.

    Returns
    -------
    Callable
        Cached source of this Dataset.
    """

    @source(
        variable,
        "sim2",
        service="sim2",
        license="etalab-2.0",
        period="required",
        kind="fields",
        names=(member.variable,),
        selectors=("extent",),
    )
    def sim2(spec, request: Request, call: Call) -> Loaded:
        """Load one Dataset of a SIM2 product over the box and period.

        Parameters
        ----------
        spec : Sim2Series
            Entry `sim2` of `[data.<variable>]`.
        request : Request
            Box, period and cache folder asked.
        call : Call
            Bounds, network numbers and data folder of the run.

        Returns
        -------
        Loaded
            Daily grid in the internal unit, in EPSG:2154.
        """
        ds = _cube(request, call, list(dict.fromkeys(member.parameters)))
        da = ds[member.parameters[0]]
        for parameter in member.parameters[1:]:
            da = da + ds[parameter]
        if member.scale != 1.0:
            da = da * member.scale
        if "grid_mapping" in da.attrs:
            da = da.copy()
            da.attrs.pop("grid_mapping", None)
        out = da.to_dataset(name=member.variable).drop_vars("spatial_ref", errors="ignore")
        out[member.variable].attrs["units"] = INTERNAL_UNIT[variable]
        out.attrs.update(crs=SIM2_CRS, frequency="D")
        return Loaded(variable=variable, fields=(out,))

    return sim2


def sim2_source(variable: str) -> Callable:
    """The `<variable>_sim2` source: one cached call per component of the product.

    Parameters
    ----------
    variable : str
        Climate variable, a key of `PRODUCTS`.

    Returns
    -------
    Callable
        Source function of the variable.
    """
    parts = {key: _sim2_member(variable, m) for key, m in PRODUCTS[variable].items()}

    def sim2(spec, request: Request, call: Call) -> Loaded:
        """Load the components of a SIM2 variable that the entry asks.

        Parameters
        ----------
        spec : Sim2Series
            Entry `sim2` of `[data.<variable>]`, with `components`.
        request : Request
            Box and period asked.
        call : Call
            Call of the run.

        Returns
        -------
        Loaded
            One grid per component.
        """
        keys = spec.components or DEFAULT_COMPONENTS.get(variable, ("",))
        loaded = [parts[key](spec, request, call) for key in keys]
        return Loaded(
            variable=variable,
            fields=tuple(f for item in loaded for f in item.fields),
            files=tuple(f for item in loaded for f in item.files),
            provenance=tuple(p for item in loaded for p in item.provenance),
        )

    return sim2


# -- Explore2 -------------------------------------------------------------------------------------

EXPLORE2_NAMES = {"precipitation": "prtotAdjust", "pet": "evspsblpotAdjust"}
DAILY_RATES = {"mm/day", "mm/d", "mm day-1", "mm d-1", "mm.j-1", "mm/j"}
STANDARD_CALENDARS = ("standard", "gregorian", "proleptic_gregorian")
METRE_TOKENS = {"m", "metre", "metres", "meter", "meters"}
HECTOMETRE_TOKENS = {"hm", "hectometre", "hectometres", "hectometer", "hectometers"}


def _explore2_grid(ds, variable: str) -> tuple[str, str]:
    """The name and the unit of the grid of the file the variable is read from.

    Parameters
    ----------
    ds : xarray.Dataset
        Explore2 file, opened. Set in `data.climate._explore2_dataset`.
    variable : str
        Climate variable read.

    Returns
    -------
    name : str
        Name of the grid in the file.
    unit : str
        Unit of the grid.

    Raises
    ------
    DataError
        When the file holds no single grid or the grid declares no unit.
    """
    if variable in EXPLORE2_NAMES:
        return EXPLORE2_NAMES[variable], "kg m-2 s-1"
    grids = [n for n, da in ds.data_vars.items() if {"time", "y", "x"} <= set(da.dims)]
    if len(grids) != 1:
        raise DataError(
            f"[data.{variable}] explore2 file holds {len(grids)} (time, y, x) grids, one is read: keep one variable per file",
            code="E201",
        )
    unit = ds[grids[0]].attrs.get("units")
    if not unit:
        raise DataError(
            f"[data.{variable}] grid {grids[0]!r} declares no units: add the units attribute to the file",
            code="E201",
        )
    return grids[0], str(unit)


def _metres(units: object) -> float:
    """Give the factor that turns a length unit into metres.

    Parameters
    ----------
    units : object
        Unit of the x or y axis, metres or hectometres. Set in `data.climate._explore2_dataset`.

    Returns
    -------
    float
        Factor, 1 or 100.

    Raises
    ------
    DataError
        When the unit is neither.
    """
    token = str(units).strip().lower()
    if token in METRE_TOKENS:
        return 1.0
    if token in HECTOMETRE_TOKENS:
        return 100.0
    raise DataError(
        f"explore2 x/y units {units!r} are neither metres nor hectometres: convert the coordinates",
        code="E201",
    )


def _reproject(x: np.ndarray, y: np.ndarray, src: str, dst: str):
    """Reproject coordinates from one CRS to another.

    Parameters
    ----------
    x : np.ndarray
        First coordinates in `src`, 1-D axis or array. Set in `data.climate._explore2_dataset`.
    y : np.ndarray
        Second coordinates in `src`, 1-D axis or array. Set in `data.climate._explore2_dataset`.
    src : str
        CRS of the input.
    dst : str
        CRS of the output.

    Returns
    -------
    tuple of np.ndarray
        x and y in `dst`, 2-D when the inputs are two axes.
    """
    from pyproj import Transformer

    if x.ndim == 1 and y.ndim == 1:
        x, y = np.meshgrid(x, y, indexing="xy")
    xt, yt = Transformer.from_crs(src, dst, always_xy=True).transform(x, y)
    return np.asarray(xt, dtype=float), np.asarray(yt, dtype=float)


def _range(coord: np.ndarray, lo: float, hi: float, what: str) -> slice:
    """Give the slice of the coordinates between two bounds.

    Parameters
    ----------
    coord : np.ndarray
        Coordinates of an axis. Set in `data.climate._explore2_dataset`.
    lo : float
        Lower bound, included. Set in `data.climate._explore2_dataset`.
    hi : float
        Upper bound, included. Set in `data.climate._explore2_dataset`.
    what : str
        Name of the axis, for the message.

    Returns
    -------
    slice
        Slice of the indices.

    Raises
    ------
    DataError
        When no coordinate lies between the bounds.
    """
    inside = np.flatnonzero((coord >= lo) & (coord <= hi))
    if inside.size == 0:
        raise DataError(
            f"explore2 file covers no cell on the {what} axis between {lo:.0f} and {hi:.0f}: use a file that covers the site",
            code="E206",
        )
    return slice(int(inside.min()), int(inside.max()) + 1)


def _nearest_stack(values: np.ndarray, sx, sy, tx1d, ty1d) -> np.ndarray:
    """Nearest source cell with data of each target cell, per slice of the stack.

    A slice that holds no data at all stays NaN: the run refuses it later, when the
    grid is put on the mesh cells, rather than reading it as a zero.

    Parameters
    ----------
    values : np.ndarray
        Source grid, (time, rows, columns). Set in `data.climate._explore2_dataset`.
    sx : np.ndarray
        x of each source cell in EPSG:2154, in m, (rows, columns). From `data.climate._reproject`.
    sy : np.ndarray
        y of each source cell in EPSG:2154, in m, (rows, columns). From `data.climate._reproject`.
    tx1d : np.ndarray
        x axis of the target grid, in m. Set in `data.climate._explore2_dataset`.
    ty1d : np.ndarray
        y axis of the target grid, in m. Set in `data.climate._explore2_dataset`.

    Returns
    -------
    np.ndarray
        Resampled values, (time, len(ty1d), len(tx1d)).
    """
    from scipy.spatial import cKDTree

    tx, ty = np.meshgrid(tx1d, ty1d, indexing="xy")
    nrow, ncol = ty1d.size, tx1d.size
    flat = values.reshape(values.shape[0], -1)
    src = np.column_stack([sx.ravel(), sy.ravel()])
    target = np.column_stack([tx.ravel(), ty.ravel()])
    out = np.full((flat.shape[0], nrow, ncol), np.nan)
    for i in range(flat.shape[0]):
        finite = np.isfinite(flat[i])
        if not finite.any():
            continue
        _, idx = cKDTree(src[finite]).query(target)
        out[i] = flat[i][finite][idx].reshape(nrow, ncol)
    return out


def _explore2_dataset(path: Path, variable: str, request: Request):
    """The file as a regular (time, y, x) Dataset in mm/day on an 8 km grid of EPSG:2154.

    The native SAFRAN grid is regular in EPSG:27572, and its centres turn into a warped
    set of points in EPSG:2154, resampled by nearest neighbour onto a regular grid of
    the same spacing. The cut by box and period happens before any value is read.

    Parameters
    ----------
    path : Path
        Explore2 NetCDF file. Set in `data.climate.explore2_source.explore2`.
    variable : str
        Climate variable read.
    request : Request
        Box in EPSG:2154 and period asked.

    Returns
    -------
    xarray.Dataset
        Grid (time, y, x) in mm/day, with `crs` and `frequency`.

    Raises
    ------
    DataError
        When the calendar, the units, the box or the period is refused.
    """
    import pandas as pd
    import xarray as xr
    from xarray.coding.times import decode_cf_datetime

    ds = xr.open_dataset(path, decode_times=False)
    calendar = str(ds["time"].attrs.get("calendar", "standard"))
    if calendar.lower() not in STANDARD_CALENDARS:
        raise DataError(
            f"[data.{variable}] explore2 file uses the {calendar!r} calendar, only the standard one is read: convert the file",
            code="E201",
        )
    units = ds["time"].attrs.get("units")
    if not units:
        raise DataError(
            "explore2 time coordinate declares no units: add the units attribute",
            code="E201",
        )
    dates = decode_cf_datetime(
        ds["time"].values, units=str(units), calendar=calendar, use_cftime=False
    )
    name, source_unit = _explore2_grid(ds, variable)
    x = ds["x"].values.astype(float) * _metres(ds["x"].attrs.get("units"))
    y = ds["y"].values.astype(float) * _metres(ds["y"].attrs.get("units"))
    xmin, ymin, xmax, ymax = _in_lambert(variable, "explore2", request)
    corners_x, corners_y = _reproject(
        np.array([xmin, xmin, xmax, xmax]),
        np.array([ymin, ymax, ymin, ymax]),
        SIM2_CRS,
        EXPLORE2_NATIVE_CRS,
    )
    cell = EXPLORE2_CELL_M
    x_slice = _range(x, corners_x.min() - cell, corners_x.max() + cell, "x")
    y_slice = _range(y, corners_y.min() - cell, corners_y.max() + cell, "y")
    inside = np.flatnonzero(
        (dates >= np.datetime64(request.start)) & (dates <= np.datetime64(request.end))
    )
    if inside.size == 0:
        raise DataError(
            f"explore2 file holds no day between {request.start:%Y-%m-%d} and {request.end:%Y-%m-%d}: use a file that covers the run",
            code="E206",
        )
    t_slice = slice(int(inside.min()), int(inside.max()) + 1)
    values = np.asarray(ds[name].isel(x=x_slice, y=y_slice, time=t_slice).values, dtype=float)
    kept = dates[t_slice]
    # the step of the file, not of the window: one month of a monthly file is still monthly
    step_days = (
        float(np.median(np.diff(dates).astype("timedelta64[h]").astype(float))) / HOURS_PER_DAY
        if len(dates) > 1
        else 0.0
    )
    frequency = "D" if step_days < MONTHLY_STEP_DAYS else "MS"
    token = source_unit.strip().lower()
    if frequency == "MS" and token in ("mm", "mm/month"):  # the total of each month
        days = np.asarray([pd.Timestamp(d).days_in_month for d in kept], dtype=float)
        values = values / days[:, np.newaxis, np.newaxis]
    elif token != "mm" and token not in DAILY_RATES:  # a daily file in mm holds each day
        values = convert(values, source_unit, "mm/day")
    sx, sy = _reproject(x[x_slice], y[y_slice], EXPLORE2_NATIVE_CRS, SIM2_CRS)
    tx = np.arange(
        math.floor(sx.min() / cell) * cell, math.ceil(sx.max() / cell) * cell + cell, cell
    )
    ty = np.arange(
        math.floor(sy.min() / cell) * cell, math.ceil(sy.max() / cell) * cell + cell, cell
    )
    out = xr.Dataset(
        {variable: (("time", "y", "x"), _nearest_stack(values, sx, sy, tx, ty))},
        coords={"time": kept, "y": ty, "x": tx},
    )
    out[variable].attrs.update(units="mm/day", source_unit=source_unit)
    out.attrs.update(crs=SIM2_CRS, frequency=frequency)
    return out


def explore2_source(variable: str) -> Callable:
    """The `<variable>_explore2` source: the file the section names, read at each run.

    Parameters
    ----------
    variable : str
        Climate variable served by Explore2.

    Returns
    -------
    Callable
        Source function of the variable.
    """

    @source(
        variable,
        "explore2",
        license="etalab-2.0",
        period="required",
        kind="fields",
        names=(variable,),
        selectors=("extent",),
    )
    def explore2(spec, request: Request, call: Call) -> Loaded:
        """Load the Explore2 file of the entry over the box and period.

        Parameters
        ----------
        spec : Explore2Series
            Entry `explore2` of `[data.<variable>]`, with `path`.
        request : Request
            Box and period asked.
        call : Call
            Its root resolves a relative path.

        Returns
        -------
        Loaded
            Grid and the file read.

        Raises
        ------
        NotFoundError
            When the file does not exist.
        """
        path = call.root / spec.path
        if not path.is_file():
            raise NotFoundError(f"[data.{variable}] explore2 file not found: {path}. Fix the path")
        return Loaded(
            variable=variable, fields=(_explore2_dataset(path, variable, request),), files=(path,)
        )

    return explore2


# -- files: NetCDF and GeoTIFF --------------------------------------------------------------------


def _masked(da, nodata):
    """Replace the no-data code of a grid by NaN.

    Parameters
    ----------
    da : xarray.DataArray
        Values in the unit of the source. Set in `data.climate._read_netcdf`.
    nodata : float
        Code of a missing cell, NaN when there is none. Set in `data.climate._read_netcdf`.

    Returns
    -------
    xarray.DataArray
        Values as float.
    """
    code = float(nodata)
    values = da.astype(float)
    return values if np.isnan(code) else values.where(values != code)


def _attr(attrs, keys: tuple[str, ...]):
    """Read the first filled attribute among several names.

    Parameters
    ----------
    attrs : dict
        Attributes of a NetCDF. Set in `data.climate._read_netcdf`.
    keys : tuple[str, ...]
        Names, in order of preference. Set in `data.climate._crs_of` or `data.climate._read_netcdf`.

    Returns
    -------
    object
        Value, or None.
    """
    if isinstance(attrs, dict):
        for key in keys:
            raw = attrs.get(key)
            if raw is not None and str(raw).strip():
                return raw
    return None


def _encoded_fill(encoding):
    """The finite fill value of the file. A NaN one is what every writer adds, so it is none.

    Parameters
    ----------
    encoding : dict
        Encoding of a variable, as xarray keeps it. Set in `data.climate._read_netcdf`.

    Returns
    -------
    float
        Fill value, or None.
    """
    if isinstance(encoding, dict):
        for key in ("_FillValue", "missing_value"):
            raw = encoding.get(key)
            try:
                number = float(raw)
            except (TypeError, ValueError):
                continue
            if number == number:
                return raw.item() if hasattr(raw, "item") else raw
    return None


def _crs_of(ds, var: str, fallback: str | None, label: str) -> str:
    """Find the CRS of a NetCDF variable.

    Parameters
    ----------
    ds : xarray.Dataset
        File opened. Set in `data.climate._read_netcdf`.
    var : str
        Name of the variable.
    fallback : str | None
        CRS of the entry, used when the file declares none.
    label : str
        File name, for the message. Set in `data.climate.file_source.file`.

    Returns
    -------
    str
        CRS as text.

    Raises
    ------
    DataError
        When neither the file nor the entry gives a CRS.
    """
    import rioxarray  # noqa: F401

    if ds.rio.crs is not None:
        return str(ds.rio.crs)
    found = _attr(ds[var].attrs, ("crs", "crs_wkt", "spatial_ref")) or _attr(
        ds.attrs, ("crs", "crs_wkt", "spatial_ref")
    )
    mapping = ds[var].attrs.get("grid_mapping")
    if found is None and mapping and mapping in ds:
        found = _attr(ds[mapping].attrs, ("crs_wkt", "spatial_ref", "crs"))
        if found is None and ds[mapping].attrs.get("epsg_code") is not None:
            found = f"EPSG:{int(ds[mapping].attrs['epsg_code'])}"
    if found is None and fallback and str(fallback).strip():
        found = str(fallback).strip()
    if found is None:
        raise DataError(
            f"{label} must declare CRS metadata. Write it in the file, or set crs on the source",
            code="E201",
        )
    return str(found).strip()


def _read_netcdf(path: Path, variable: str, spec, request: Request) -> Loaded:
    """A NetCDF of the user as a Dataset of `variable`, in the internal unit.

    Parameters
    ----------
    path : Path
        NetCDF file. Set in `data.climate.file_source.file`.
    variable : str
        Climate variable read.
    spec : FileSeries
        Entry `file` or `url` of `[data.<variable>]`, with the unit, CRS and no-data code.
    request : Request
        Period asked.

    Returns
    -------
    Loaded
        Grid of the file in the internal unit.

    Raises
    ------
    DataError
        When the variable, no-data, CRS, coordinates or time axis is refused.
    """
    import pandas as pd
    import xarray as xr

    target = INTERNAL_UNIT[variable]
    ds = xr.open_dataset(path)
    name = spec.variable or variable
    if name not in ds.data_vars:
        raise DataError(
            f"{path.name} does not contain variable {name!r}, it has {list(ds.data_vars)}. Set variable to one of them",
            code="E201",
        )
    if name != variable:
        ds = ds.rename({name: variable})
    # xarray moves _FillValue to the encoding when it masks: read it before any conversion.
    declared = _attr(ds[variable].attrs, ("nodata", "_FillValue", "missing_value"))
    if declared is None:
        declared = _encoded_fill(ds[variable].encoding)
    unit = spec.unit
    if not (unit and str(unit).strip()):
        unit = _attr(ds[variable].attrs, ("units", "unit")) or _attr(ds.attrs, ("units", "unit"))
    unit = str(unit).strip() if unit else target
    nodata = declared if declared is not None else spec.nodata
    if nodata is None:
        raise DataError(
            f"{path.name} must declare a nodata value: an attribute 'nodata', '_FillValue' or 'missing_value' on the variable, or nodata on the source",
            code="E201",
        )
    # A nodata value is a code in the source unit: mask it before the conversion.
    ds[variable] = _masked(ds[variable], nodata)
    if unit != target:
        ds = ds.copy()
        ds[variable] = convert(ds[variable].astype(float), unit, target)
    ds[variable].attrs = dict(ds[variable].attrs)
    ds[variable].attrs.update(units=target, source_unit=unit, nodata=nodata)
    crs = _crs_of(ds, variable, spec.crs, path.name)
    if not any(n in {c.lower() for c in ds.coords} for n in ("x", "lon", "longitude", "lambx")):
        raise DataError(f"{path.name} must expose x/y or lon/lat coordinates", code="E201")
    time_dim = next((n for n in ("time", "t", "datetime", "date", "TIME") if n in ds.dims), None)
    if time_dim is not None:
        if request.start is not None:
            ds = ds.sel({time_dim: slice(request.start.isoformat(), request.end.isoformat())})
        index = pd.DatetimeIndex(ds[time_dim].values)
        if len(index) == 0:
            raise DataError(
                f"{path.name} holds no date in the period {request.start} to {request.end}. Use a file that covers the run",
                code="E206",
            )
        if len(index) >= 3 and pd.infer_freq(index) is None:
            raise DataError(f"{path.name} must declare a regular time axis", code="E201")
    ds = ds[[variable]]
    ds.attrs["crs"] = crs
    return Loaded(variable=variable, fields=(ds,), files=(path,))


def _read_geotiff(path: Path, variable: str, spec) -> Loaded:
    """A GeoTIFF of the user as a static raster in the internal unit, NaN where no data.

    Parameters
    ----------
    path : Path
        GeoTIFF file. Set in `data.climate.file_source.file`.
    variable : str
        Climate variable read.
    spec : FileSeries
        Entry `file` or `url` of `[data.<variable>]`, with the unit.

    Returns
    -------
    Loaded
        One static raster, band 1.

    Raises
    ------
    DataError
        When the file declares no CRS or no no-data value.
    """
    import rasterio

    from hydromodpy.terrain.dem import Raster

    with rasterio.open(path) as src:
        if src.crs is None:
            raise DataError(f"{path.name} must declare a CRS. Write the file with one", code="E201")
        if src.nodata is None:
            raise DataError(
                f"{path.name} must declare a nodata value. Write the file with one", code="E201"
            )
        values = src.read(1).astype(float)
        nodata, crs, transform = src.nodata, str(src.crs), src.transform
    if not np.isnan(nodata):
        values = np.where(values != float(nodata), values, np.nan)
    unit = (spec.unit or "").strip() or INTERNAL_UNIT[variable]
    values = np.asarray(convert(values, unit, INTERNAL_UNIT[variable]), dtype=float)
    raster = Raster(values, tuple(transform)[:6], crs, float(nodata))
    return Loaded(variable=variable, rasters=(raster,), files=(path,))


# -- the file source ---------------------------------------------------------------------------------


def file_source(variable: str) -> Callable:
    """The `<variable>_file` source: a folder of chronicles, a chronicle, a .nc or a .tif.

    Parameters
    ----------
    variable : str
        Climate variable served.

    Returns
    -------
    Callable
        Source function of the variable.
    """

    @source(variable, "file", kind="files")
    def file(spec, request: Request, call: Call) -> Loaded:
        """Read the file or folder of a climate entry.

        Parameters
        ----------
        spec : FileSeries
            Entry `file` or `url` of `[data.<variable>]`, with `path`.
        request : Request
            Mask, box and period asked.
        call : Call
            Its root resolves a relative path.

        Returns
        -------
        Loaded
            Station series, grid or raster.

        Raises
        ------
        DataError
            When the format or the content is refused.
        NotFoundError
            When the path does not exist.
        """
        path = call.root / spec.path
        if not path.exists():
            raise NotFoundError(
                f"[data.{variable}] file source path not found: {path}. Fix the path"
            )
        suffix = path.suffix.lower()
        if path.is_dir() or suffix == ".csv":
            return read_chronicles(
                spec,
                request,
                call,
                variable=variable,
                unit=INTERNAL_UNIT[variable],
                default_unit=INTERNAL_UNIT[variable],
            )
        if suffix == ".nc":
            return _read_netcdf(path, variable, spec, request)
        if suffix in (".tif", ".tiff"):
            return _read_geotiff(path, variable, spec)
        raise DataError(
            f"[data.{variable}] unsupported file format {path.suffix!r}. Use a folder of chronicles, one .csv chronicle, a .nc or a .tif",
            code="E201",
        )

    return file


VARIABLES = tuple(PRODUCTS)
FILES = {v: file_source(v) for v in VARIABLES}

SOURCES = {
    **{f"{v}_file": FILES[v] for v in VARIABLES},
    **{f"{v}_url": url_source(v, FILES[v]) for v in VARIABLES},
    **{f"{v}_sim2": sim2_source(v) for v in VARIABLES},
    **{f"{v}_explore2": explore2_source(v) for v in EXPLORE2_VARIABLES},
}

SECTIONS = {
    "precipitation": PrecipitationData,
    "pet": PetData,
    "temperature": TemperatureData,
    "humidity": HumidityData,
    "radiation": RadiationData,
    "wind": WindData,
    "soil_moisture": SoilMoistureData,
    "runoff": RunoffData,
}
