"""Climate series on a grid or at stations: SIM2, Explore2, user files and URLs.

Nine variables share one reader: precipitation, etp, temperature, humidity, radiation,
wind, soil_moisture, recharge and runoff. Each has a source `sim2` (the GeoSAS EDR
cube), `file` (a folder of station chronicles, one chronicle, a NetCDF or a GeoTIFF) and
`url` (a download through the generic url source). Precipitation, etp, recharge and runoff
add `explore2`, a local DRIAS NetCDF read with no network. The synthetic recharge lives in
`recharge.py`.

A function reads `(spec, request, call)` and returns a `Loaded`. Gridded series are
`xarray` Datasets in the internal unit of the variable, with `crs` in the attributes of the
Dataset. Station series are `Record`s in the internal unit. The `SOURCES` dict at the end
holds one line per (variable, source), the section classes are in `SECTIONS`.
"""

from __future__ import annotations

import math
import os
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Annotated, ClassVar, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, model_validator

from hydromodpy.call import Call
from hydromodpy.errors import DataError, NotFoundError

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
SIM2_URL = "https://api.geosas.fr/edr/collections/safran-isba/cube"
SIM2_TIMEOUT_S = 120.0
EXPLORE2_NATIVE_CRS = "EPSG:27572"
EXPLORE2_CELL_M = 8000.0
J_CM2_TO_MJ_M2 = 0.01
"""1 J/cm2 = 1e4 J/m2 = 0.01 MJ/m2."""


# -- the SIM2 products ----------------------------------------------------------------------------


class Member:
    """One Dataset of a SIM2 product: its name, the EDR parameters it sums, a scale."""

    __slots__ = ("parameters", "scale", "variable")

    def __init__(self, variable: str, parameters: tuple[str, ...], scale: float = 1.0) -> None:
        self.variable = variable
        self.parameters = parameters
        self.scale = scale


def _single(variable: str, parameter: str) -> dict[str, Member]:
    return {"": Member(variable, (parameter,))}


PRODUCTS: dict[str, dict[str, Member]] = {
    "etp": _single("etp", "ETP_Q"),
    "humidity": _single("humidity", "HU_Q"),
    "precipitation": {
        "liquid": Member("precipitation_liquid", ("PRELIQ_Q",)),
        "solid": Member("precipitation_solid", ("PRENEI_Q",)),
        "total": Member("precipitation_total", ("PRELIQ_Q", "PRENEI_Q")),
    },
    "radiation": {
        "atmospheric": Member("radiation_atmospheric", ("DLI_Q",), J_CM2_TO_MJ_M2),
        "visible": Member("radiation_visible", ("SSI_Q",), J_CM2_TO_MJ_M2),
    },
    "recharge": _single("recharge", "DRAINC_Q"),
    "runoff": _single("runoff", "RUNC_Q"),
    "soil_moisture": _single("soil_moisture_index", "SWI_Q"),
    "temperature": _single("temperature", "T_Q"),
    "wind": _single("wind", "FF_Q"),
}
"""The nine SIM2 variables: each key of a product is a `components` value."""

DEFAULT_COMPONENTS = {"precipitation": ("total",), "radiation": ("atmospheric", "visible")}
EXPLORE2_VARIABLES = ("precipitation", "etp", "recharge", "runoff")


# -- options --------------------------------------------------------------------------------------


class Series(FileOptions):
    """What the four sources of a climate variable share, the v2 keys."""

    components: list[str] | None = Field(
        None,
        description="Parts of a SIM2 product: liquid, solid, total (precipitation), "
        "atmospheric, visible (radiation). Unset: total, or both radiation parts.",
    )
    crs: str | None = Field(None, description="CRS of a NetCDF that declares none.")
    nodata: float | int | str | None = Field(
        None, description="No-data code of a NetCDF that declares none."
    )


class FileSeries(Series):
    """`source = "file"`: a folder of chronicles, one chronicle, a NetCDF or a GeoTIFF."""

    source: Literal["file"]

    @model_validator(mode="after")
    def _has_path(self) -> FileSeries:
        if self.path is None:
            raise ValueError(
                "file source needs 'path' (a folder with its location file and chronicles, "
                "one .csv chronicle, a .nc or a .tif)"
            )
        return self


class UrlSeries(Series, UrlOptions):
    """`source = "url"`: the file is downloaded into the cache, then read as a file."""

    source: Literal["url"]


class Sim2Series(Series):
    """`source = "sim2"`: the SAFRAN-ISBA cube of the GeoSAS EDR service, in EPSG:2154."""

    source: Literal["sim2"]

    @model_validator(mode="after")
    def _no_path(self) -> Sim2Series:
        if self.path is not None:
            raise ValueError("sim2 source reads no file: drop 'path', or use source = 'file'")
        return self


class Explore2Series(Series):
    """`source = "explore2"`: a local DRIAS Explore2 NetCDF, no network."""

    source: Literal["explore2"]

    @model_validator(mode="after")
    def _has_path(self) -> Explore2Series:
        if self.path is None:
            raise ValueError("explore2 source needs 'path' (a local DRIAS Explore2 NetCDF file)")
        return self


ClimateSeries = Annotated[
    FileSeries | UrlSeries | Sim2Series | Explore2Series, Field(discriminator="source")
]


class Section(Window):
    """`[data.<variable>]`: a window and the sources that fill the variable.

    An empty `sources` is a section nobody wrote: the variable is not loaded.
    """

    variable: ClassVar[str] = ""
    sources: list[ClimateSeries] = Field(
        default_factory=list, description="Data sources of the variable, the first one is read."
    )

    @model_validator(mode="after")
    def _served(self) -> Section:
        for entry in self.sources:
            if not isinstance(entry, Series):  # the synthetic source of the recharge
                continue
            if entry.source == "explore2" and self.variable not in EXPLORE2_VARIABLES:
                raise ValueError(
                    f"explore2 source does not serve [data.{self.variable}]: "
                    f"it serves {', '.join(EXPLORE2_VARIABLES)}"
                )
            parts = PRODUCTS.get(self.variable, {})
            if entry.components is None:
                continue
            if len(parts) < 2:
                raise ValueError(f"[data.{self.variable}] has no components")
            unknown = sorted(set(entry.components) - set(parts))
            if unknown or not entry.components:
                raise ValueError(
                    f"[data.{self.variable}] components {unknown or entry.components} "
                    f"unknown, write some of {sorted(parts)}"
                )
        return self


class PrecipitationData(Section):
    """[data.precipitation]"""

    variable: ClassVar[str] = "precipitation"


class TemperatureData(Section):
    """[data.temperature]"""

    variable: ClassVar[str] = "temperature"


class HumidityData(Section):
    """[data.humidity]"""

    variable: ClassVar[str] = "humidity"


class RadiationData(Section):
    """[data.radiation]"""

    variable: ClassVar[str] = "radiation"


class WindData(Section):
    """[data.wind]"""

    variable: ClassVar[str] = "wind"


class SoilMoistureData(Section):
    """[data.soil_moisture]"""

    variable: ClassVar[str] = "soil_moisture"


class EtpData(Section):
    """[data.etp] sources, or a formula computed from the temperature."""

    variable: ClassVar[str] = "etp"
    formula: str | None = Field(
        None,
        description="Compute the etp from the daily temperature instead of loading it. "
        "The name is checked by the model layer.",
    )

    @model_validator(mode="after")
    def _sources_xor_formula(self) -> EtpData:
        if self.sources and self.formula is not None:
            raise ValueError(
                "[data.etp] takes its etp from sources or computes it with a formula: "
                "write [[data.etp.sources]], or formula = 'oudin', one of the two"
            )
        return self


class RunoffData(Section):
    """[data.runoff]"""

    variable: ClassVar[str] = "runoff"
    station: str | None = Field(
        None, description="Chronicle this section reads in a station source. Unset: [site] gauge."
    )


class ClosureWindow(BaseModel):
    """A closed range of days, both included."""

    model_config = ConfigDict(extra="forbid")
    start: date = Field(description="First day F is computed on, ISO date.")
    end: date = Field(description="Last day F is computed on, included, ISO date.")

    @model_validator(mode="after")
    def _ordered(self) -> ClosureWindow:
        if self.end < self.start:
            raise ValueError(
                f"[data.volume_closure] window ends on {self.end}, before it starts on "
                f"{self.start}: swap the two dates"
            )
        return self


class VolumeClosureOptions(BaseModel):
    """[data.volume_closure] one factor F on the recharge and the runoff. The closure is lot 3."""

    model_config = ConfigDict(extra="forbid")
    factor: Literal["gauge"] | Annotated[float, Field(gt=0.0, allow_inf_nan=False)] = Field(
        description='"gauge" computes F against the gauge over the window, a number is F by hand.'
    )
    window: ClosureWindow | None = Field(
        None, description='Days F is computed on, only with factor = "gauge". Unset: the run.'
    )

    @model_validator(mode="before")
    @classmethod
    def _factor_is_written(cls, data: object) -> object:
        if isinstance(data, dict) and "factor" not in data:
            raise ValueError(
                '[data.volume_closure] turns on only with factor written: factor = "gauge" '
                "computes F against the gauge, factor = <number> applies F written by hand. "
                "Remove the section to keep the forcing as it is"
            )
        return data

    @model_validator(mode="after")
    def _one_form(self) -> VolumeClosureOptions:
        if self.factor != "gauge" and self.window is not None:
            raise ValueError(
                '[data.volume_closure] window is read only when factor = "gauge": a written '
                'factor reads no window. Remove window, or write factor = "gauge"'
            )
        return self


# -- SIM2 -----------------------------------------------------------------------------------------


def _in_lambert(variable: str, name: str, request: Request) -> tuple[float, float, float, float]:
    """The box of the request, which a SIM2 or Explore2 call needs in EPSG:2154."""
    crs = (request.crs or SIM2_CRS).upper().replace(" ", "")
    if crs != SIM2_CRS or request.bbox is None:
        raise DataError(
            f"[data.{variable}] {name} is asked in {SIM2_CRS} and the request carries a box in "
            f"{request.crs}. Convert the extent to {SIM2_CRS} first",
            code="E207",
        )
    return request.bbox


def _cube(request: Request, call: Call, parameters: list[str]):
    """The SIM2 cube of the request, as a NetCDF read in memory."""
    import xarray as xr

    box = _in_lambert(request.variable, "sim2", request)
    params = {
        "bbox": ",".join(str(v) for v in box),
        "crs": SIM2_CRS,
        "parameter-name": ",".join(parameters),
        "f": "Netcdf4",
        "datetime": f"{request.start:%Y-%m-%d}/{request.end:%Y-%m-%d}",
    }
    resp = http.get(call, SIM2_URL, params, timeout=SIM2_TIMEOUT_S)
    if resp.status_code >= 400:
        raise DataError(
            f"SIM2 EDR API error {resp.status_code} for {SIM2_URL}: {resp.text[:200]}. "
            "Check the box and the period",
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
    """The cached source of one Dataset of a SIM2 product.

    The cube is asked as NetCDF, not CoverageJSON: its axis names do not match the flat
    order of the values, which scrambles time with space. The NetCDF names the dimensions.
    """

    @source(
        variable,
        "sim2",
        period="required",
        kind="fields",
        names=(member.variable,),
        selectors=("extent",),
    )
    def sim2(spec, request: Request, call: Call) -> Loaded:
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
    """The `<variable>_sim2` source: one cached call per component of the product."""
    parts = {key: _sim2_member(variable, m) for key, m in PRODUCTS[variable].items()}

    def sim2(spec, request: Request, call: Call) -> Loaded:
        keys = spec.components or DEFAULT_COMPONENTS.get(variable, ("",))
        loaded = [parts[key](spec, request, call) for key in keys]
        return Loaded(
            variable=variable,
            fields=tuple(f for item in loaded for f in item.fields),
            files=tuple(f for item in loaded for f in item.files),
        )

    return sim2


# -- Explore2 -------------------------------------------------------------------------------------

EXPLORE2_NAMES = {"precipitation": "prtotAdjust", "etp": "evspsblpotAdjust"}
DEPTH_PER_DAY = {"mm", "mm/day", "mm/d", "mm day-1", "mm d-1", "mm.j-1", "mm/j"}
STANDARD_CALENDARS = ("standard", "gregorian", "proleptic_gregorian")
METRE_TOKENS = {"m", "metre", "metres", "meter", "meters"}
HECTOMETRE_TOKENS = {"hm", "hectometre", "hectometres", "hectometer", "hectometers"}


def _explore2_grid(ds, variable: str) -> tuple[str, str]:
    """The name and the unit of the grid of the file the variable is read from."""
    if variable in EXPLORE2_NAMES:
        return EXPLORE2_NAMES[variable], "kg m-2 s-1"
    grids = [n for n, da in ds.data_vars.items() if {"time", "y", "x"} <= set(da.dims)]
    if len(grids) != 1:
        raise DataError(
            f"[data.{variable}] reads the one (time, y, x) grid of a DRIAS Explore2 file, and "
            f"this file holds {grids or 'none'}. Keep one variable per file",
            code="E201",
        )
    unit = ds[grids[0]].attrs.get("units")
    if not unit:
        raise DataError(
            f"[data.{variable}] the grid {grids[0]!r} declares no units, so mm/day cannot be "
            "told from kg m-2 s-1. Add the units attribute to the file",
            code="E201",
        )
    return grids[0], str(unit)


def _metres(units: object) -> float:
    token = str(units).strip().lower()
    if token in METRE_TOKENS:
        return 1.0
    if token in HECTOMETRE_TOKENS:
        return 100.0
    raise DataError(
        f"DRIAS Explore2 file declares x/y units {units!r}, only metres or hectometres are read. "
        "Convert the coordinates",
        code="E201",
    )


def _reproject(x: np.ndarray, y: np.ndarray, src: str, dst: str):
    from pyproj import Transformer

    if x.ndim == 1 and y.ndim == 1:
        x, y = np.meshgrid(x, y, indexing="xy")
    xt, yt = Transformer.from_crs(src, dst, always_xy=True).transform(x, y)
    return np.asarray(xt, dtype=float), np.asarray(yt, dtype=float)


def _range(coord: np.ndarray, lo: float, hi: float, what: str) -> slice:
    inside = np.flatnonzero((coord >= lo) & (coord <= hi))
    if inside.size == 0:
        raise DataError(
            f"DRIAS Explore2 file covers no cell between {lo:.0f} and {hi:.0f} on the {what} "
            "axis. Use a file that covers the site",
            code="E206",
        )
    return slice(int(inside.min()), int(inside.max()) + 1)


def _nearest_stack(values: np.ndarray, sx, sy, tx1d, ty1d) -> np.ndarray:
    """Nearest valid source point of each target cell, for every slice of the stack."""
    from scipy.spatial import cKDTree

    tx, ty = np.meshgrid(tx1d, ty1d, indexing="xy")
    nrow, ncol = ty1d.size, tx1d.size
    flat = values.reshape(values.shape[0], -1)
    out = np.empty((values.shape[0], nrow, ncol), dtype=float)
    src = np.column_stack([sx.ravel(), sy.ravel()])
    target = np.column_stack([tx.ravel(), ty.ravel()])
    finite = np.isfinite(flat)
    if (
        flat.shape[0]
        and finite[0].any()
        and np.array_equal(finite, np.broadcast_to(finite[0], flat.shape))
    ):
        _, idx = cKDTree(src[finite[0]]).query(target)  # one lookup serves every slice
        for i in range(flat.shape[0]):
            out[i] = flat[i][finite[0]][idx].reshape(nrow, ncol)
        return out
    for i in range(flat.shape[0]):
        if not finite[i].any():
            out[i] = 0.0
            continue
        _, idx = cKDTree(src[finite[i]]).query(target)
        out[i] = flat[i][finite[i]][idx].reshape(nrow, ncol)
    return out


def _explore2_dataset(path: Path, variable: str, request: Request):
    """The file as a regular (time, y, x) Dataset in mm/day on an 8 km grid of EPSG:2154.

    The native SAFRAN grid is regular in EPSG:27572, and its centres turn into a warped
    set of points in EPSG:2154. They are resampled by nearest neighbour onto a regular grid
    of the same spacing. The cut by box and period is done before any value is read.
    """
    import pandas as pd
    import xarray as xr
    from xarray.coding.times import decode_cf_datetime

    ds = xr.open_dataset(path, decode_times=False)
    calendar = str(ds["time"].attrs.get("calendar", "standard"))
    if calendar.lower() not in STANDARD_CALENDARS:
        raise DataError(
            f"[data.{variable}] the file uses the {calendar!r} calendar, and the soil reservoir "
            "needs real dates. Convert the file to the standard calendar first",
            code="E201",
        )
    units = ds["time"].attrs.get("units")
    if not units:
        raise DataError(
            "DRIAS Explore2 file: the time coordinate declares no units attribute. Add it",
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
            f"DRIAS Explore2 file holds no day between {request.start:%Y-%m-%d} and "
            f"{request.end:%Y-%m-%d}. Use a file that covers the run",
            code="E206",
        )
    t_slice = slice(int(inside.min()), int(inside.max()) + 1)
    values = np.asarray(ds[name].isel(x=x_slice, y=y_slice, time=t_slice).values, dtype=float)
    kept = dates[t_slice]
    step_days = (
        float(np.median(np.diff(kept).astype("timedelta64[h]").astype(float))) / 24.0
        if len(kept) > 1
        else 0.0
    )
    frequency = "D" if step_days < 2 else "MS"
    if source_unit.strip().lower() not in DEPTH_PER_DAY:
        values = convert(values, source_unit, "mm/day")
    elif frequency == "MS":  # a monthly file in mm holds the total of each month
        days = np.asarray([pd.Timestamp(d).days_in_month for d in kept], dtype=float)
        values = values / days[:, np.newaxis, np.newaxis]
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
    """The `<variable>_explore2` source: the file the section names, read at each run."""

    @source(
        variable,
        "explore2",
        period="required",
        kind="fields",
        names=(variable,),
        selectors=("extent",),
    )
    def explore2(spec, request: Request, call: Call) -> Loaded:
        path = call.data_root / spec.path
        if not path.is_file():
            raise NotFoundError(f"[data.{variable}] explore2 file not found: {path}. Fix the path")
        return Loaded(
            variable=variable, fields=(_explore2_dataset(path, variable, request),), files=(path,)
        )

    return explore2


# -- files: NetCDF and GeoTIFF --------------------------------------------------------------------


def _masked(da, nodata):
    code = float(nodata)
    values = da.astype(float)
    return values if np.isnan(code) else values.where(values != code)


def _attr(attrs, keys: tuple[str, ...]):
    if isinstance(attrs, dict):
        for key in keys:
            raw = attrs.get(key)
            if raw is not None and str(raw).strip():
                return raw
    return None


def _encoded_fill(encoding):
    """The finite fill value of the file. A NaN one is what every writer adds, so it is none."""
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
    """A NetCDF of the user as a Dataset of `variable`, in the internal unit."""
    import pandas as pd
    import xarray as xr

    target = INTERNAL_UNIT[variable]
    ds = xr.open_dataset(path)
    if variable not in ds.data_vars:
        raise DataError(
            f"{path.name} does not contain variable {variable!r}, it has {list(ds.data_vars)}. "
            f"Rename the variable to {variable!r}",
            code="E201",
        )
    # xarray moves _FillValue to the encoding when it masks: read it before any conversion.
    declared = _attr(ds[variable].attrs, ("nodata", "_FillValue", "missing_value"))
    if declared is None:
        declared = _encoded_fill(ds[variable].encoding)
    unit = spec.source_unit
    if not (unit and str(unit).strip()):
        unit = _attr(ds[variable].attrs, ("units", "unit")) or _attr(ds.attrs, ("units", "unit"))
    unit = str(unit).strip() if unit else target
    nodata = declared if declared is not None else spec.nodata
    if nodata is None:
        raise DataError(
            f"{path.name} must declare a nodata value: an attribute 'nodata', '_FillValue' "
            "or 'missing_value' on the variable, or nodata on the source",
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
                f"{path.name} holds no date in the period {request.start} to {request.end}. "
                "Use a file that covers the run",
                code="E206",
            )
        if len(index) >= 3 and pd.infer_freq(index) is None:
            raise DataError(f"{path.name} must declare a regular time axis", code="E201")
    ds = ds[[variable]]
    ds.attrs["crs"] = crs
    return Loaded(variable=variable, fields=(ds,), files=(path,))


def _read_geotiff(path: Path, variable: str, spec) -> Loaded:
    """A GeoTIFF of the user as a static raster in the internal unit, NaN where no data."""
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
    unit = (spec.source_unit or "").strip() or INTERNAL_UNIT[variable]
    values = np.asarray(convert(values, unit, INTERNAL_UNIT[variable]), dtype=float)
    raster = Raster(values, tuple(transform)[:6], crs, float(nodata))
    return Loaded(variable=variable, rasters=(raster,), files=(path,))


# -- files ---------------------------------------------------------------------------------------


def file_source(variable: str) -> Callable:
    """The `<variable>_file` source: a folder of chronicles, a chronicle, a .nc or a .tif."""

    @source(variable, "file", kind="files")
    def file(spec, request: Request, call: Call) -> Loaded:
        path = call.data_root / spec.path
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
            f"[data.{variable}] unsupported file format {path.suffix!r}. Use a folder of "
            "chronicles, one .csv chronicle, a .nc or a .tif",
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
    "etp": EtpData,
    "temperature": TemperatureData,
    "humidity": HumidityData,
    "radiation": RadiationData,
    "wind": WindData,
    "soil_moisture": SoilMoistureData,
    "runoff": RunoffData,
}
