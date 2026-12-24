"""One export request of a run: what to write, reduced how, in which format, where.

    run = hydromodpy.runs.open("runs/nancon")
    export(run, {"variable": "head", "time": "2002-10-15", "format": "geotiff",
                 "resolution": 75.0})
    export(run, {"variable": "budget_recharge", "space": "catchment", "every": "month",
                 "statistic": "sum", "format": "csv"})

A request names variables: fields of `FIELDS`, series of `SERIES`, tables of `TABLES`,
layers of the catchment (`LAYERS`), terrain rasters (`terrain/<name>`), `"mesh"` or `"run"`
for the run itself. What
can be known without the results is refused first (`check`). Files go under
`<run>/exports/`, beside `exports/index.json`; the sealed part of the run never changes.

The reductions, in symbols. A period `t` is `[b0_t, b1_t)` of `time_bounds`, of length
`L_t = b1_t - b0_t` seconds; `v_t,i` is the field at period `t`, cell `i`, of area `A_i`,
and `s_i` the share of cell `i` in the target (`catchment_fraction`, or the share of the
cell inside a zone). Inactive cells hold NaN and never weigh.

- space, intensive field:  V_t = sum_i(v_t,i A_i s_i) / sum_i(A_i s_i)  where v is not NaN
- space, extensive field (`reduction = "sum"`, a flux per cell), summed, never averaged:
  V_t = sum_i(v_t,i s_i)
- space = "points": V_t is the value at the cell of each station.
- time, over a group of periods: `mean` is sum_t(v_t L_t) / sum_t(L_t), `sum` is
  sum_t(v_t L_t) (a rate in s-1 becomes a total: m3 s-1 -> m3), `min` and `max` are the
  plain extremes, `median` and a quantile `p` are the smallest value whose cumulative
  length reaches p sum_t(L_t).

A period belongs to the calendar month or year of its last instant `b1_t - 1 s`: one that
ends on 1 February 00:00 belongs to January.
"""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Iterable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import numpy as np
import pandas as pd
from pydantic import Field, ValidationError, field_validator

from hydromodpy.call import Call
from hydromodpy.errors import ConfigError, HmpError, NotFoundError, nearest
from hydromodpy.events import warn
from hydromodpy.fields import DIMENSIONS, FIELDS, SERIES, solute_slug
from hydromodpy.grid import Grid
from hydromodpy.io import read_document, sha256_file, write_document
from hydromodpy.options import Options, dev, expert, user
from hydromodpy.runs import FORMATS
from hydromodpy.runs.changes import Changes, changes
from hydromodpy.runs.deliver import check_destination, deliver, delivered, without_password
from hydromodpy.runs.folder import now
from hydromodpy.runs.formats import Format, Reduced, WriteContext
from hydromodpy.runs.run import Run
from hydromodpy.store import FORMAT, TABLES
from hydromodpy.terrain.delineate import CATCHMENT_TABLES, STORED_RASTERS
from hydromodpy.terrain.streams import NETWORK_TABLES
from hydromodpy.units import Length

if TYPE_CHECKING:
    import geopandas as gpd
    import xarray as xr

EXPORTS_DIR = "exports"  # the folder of a run that holds its exports, never sealed
INDEX = "hydromodpy.exports"  # schema id of exports/index.json
STATISTICS = ("mean", "min", "max", "sum", "median")
QUANTILE = re.compile(r"^p(\d+)$")  # `p10` is the 10 % quantile
RATE = re.compile(r"^(.*\S)\s*s-1$")  # a unit per second, whose sum over time is a total
MESH = "mesh"  # the mesh itself, for the msh format
RUN = "run"  # the run itself, for the metadata formats of the annex
INPUTS = "inputs"  # the files the run read, copied as they are
RASTER_PREFIX = "terrain/"
PATHLINES = "pathlines"
LAYERS = (*CATCHMENT_TABLES, *NETWORK_TABLES.values(), PATHLINES)
"""What is exported as a layer: the GeoParquet tables of a run, and one line per particle."""
DEFAULTS = {
    "field": "netcdf",
    "series": "csv",
    "table": "csv",
    "mesh": "msh",
    "layer": "geopackage",
    "raster": "geotiff",
    "inputs": "copy",
}
"""The format of each kind when neither `format` nor `file` names one."""


# -- the request ---------------------------------------------------------------------------


class ZoneOptions(Options):
    """A file of zones: `space = { path = "zones.gpkg", zone_id = "name" }`."""

    path: Path = Field(
        description="A polygon file: GeoPackage, Shapefile, GeoJSON or GeoParquet.",
        examples=["zones.gpkg"],
    )
    zone_id: str = Field("zone_id", description="Column of the file that names each zone.")


class ExportOptions(Options):
    """[[export]] One export request, with the same words as the arguments of `export`."""

    choices = ({"time": (), "period": ()},)

    variable: str | list[str] = Field(
        description="What is written: a field, a series, a table, a layer, a `terrain/<name>` "
        "raster, `mesh` for the mesh itself, `run` for the description of the run, or `inputs` for a "
        "copy of the files the run read.",
        examples=["water_table_depth", ["head", "seepage"]],
    )
    time: str | dt.date | None = user(
        None,
        unset="every step",
        description='The step that holds this date, or "first" or "last".',
        examples=["2002-10-15"],
    )
    period: tuple[str | dt.date, str | dt.date] | None = user(
        None,
        unset="the whole run",
        description="Two dates. Every step they overlap is written.",
        examples=[["2002-01-01", "2002-12-31"]],
    )
    space: Literal["catchment", "points"] | ZoneOptions | None = user(
        None,
        unset="every cell",
        description='Reduce a field to one series: over the "catchment", at the "points" of '
        "`[run.points]`, or over each polygon of a file.",
        examples=["catchment", {"path": "zones.gpkg", "zone_id": "name"}],
    )
    every: Literal["month", "year", "run"] | None = user(
        None,
        unset="the steps of the run",
        description="Group the steps in months, in years or over the whole run, with `statistic`.",
        examples=["month"],
    )
    statistic: str = Field(
        "mean",
        description='How values are grouped: mean, min, max, sum, median, or a quantile like "p10".',
    )
    format: str | None = user(
        None,
        unset="the suffix of `file`, else the usual format of what is written",
        description="Format of the file: netcdf, geotiff, csv, geopackage and so on.",
        examples=["geotiff"],
    )
    folder: Path | None = user(
        None,
        unset="`exports/`",
        description="A folder under the `exports/` of the run.",
        examples=["maps"],
    )
    file: Path | None = user(
        None,
        unset="a name made of the variable",
        description="One exact file under the `exports/` of the run.",
        examples=["depth.tif"],
    )
    crs: str | None = user(
        None,
        unset="the CRS of the site",
        description="CRS the raster or the vector file is written in.",
        examples=["EPSG:4326"],
    )
    resolution: Length | None = user(
        None,
        gt=0,
        unset="the side of the smallest cell",
        description="Pixel size of a GeoTIFF on the ground.",
        examples=["25 m"],
    )
    layer: int | None = user(
        None,
        ge=0,
        unset="every layer in NetCDF, else the only one",
        description="Layer of a field with layers, 0 at the top.",
        examples=[0],
    )
    nodata: float = expert(-9999.0, description="Value of a GeoTIFF pixel that holds no data.")
    max_pixels: int = expert(
        100_000_000,
        ge=1,
        unit="pixels",
        description="Largest GeoTIFF written. A finer raster is refused before it fills the memory.",
    )
    solute: str | None = user(
        None,
        unset="the only solute of the run",
        description="The transport whose concentration is written, by the name of its table.",
        examples=["nitrate"],
    )
    deliver_to: list[str] | None = user(
        None,
        unset="no copy",
        description="Local folders, or ftp, ftps or sftp addresses, that receive a copy.",
        examples=[["sftp://server.org/results"]],
    )
    delivery_tries: int = dev(
        3, ge=1, le=20, description="Times one file is sent before its delivery fails."
    )
    delivery_wait: float = dev(
        1.0, ge=0, unit="s", description="Wait before a file is sent again, doubled at each try."
    )

    @field_validator("statistic")
    @classmethod
    def _a_statistic(cls, value: str) -> str:
        """A quantile is written p1 to p99."""
        text = str(value).strip().lower()
        if text in STATISTICS:
            return text
        match = QUANTILE.match(text)
        if match and 0 < int(match.group(1)) < 100:
            return text
        raise ValueError(
            f"statistic {value!r} must be one of {', '.join(STATISTICS)} or a quantile 'p10'"
        )

    @field_validator("variable")
    @classmethod
    def _at_least_one(cls, value):
        """The list of variables holds at least one name."""
        names = [value] if isinstance(value, str) else list(value)
        if not names:
            raise ValueError("variable names at least one field, table or series")
        return value


def options_of(value: ExportOptions | dict[str, Any]) -> ExportOptions:
    """The request as an `ExportOptions`, refused with E101 when it does not read.

    Parameters
    ----------
    value : ExportOptions | dict[str, Any]
        Request as `ExportOptions` or as a dict with the same words.

    Returns
    -------
    ExportOptions
        The request as an `ExportOptions`.

    Raises
    ------
    ConfigError
        When the request does not read.
    """
    if isinstance(value, ExportOptions):
        return value
    try:
        return ExportOptions.model_validate(value)
    except ValidationError as error:
        first = error.errors()[0]
        where = ".".join(str(part) for part in first["loc"])
        raise ConfigError(
            f"the export request does not read: {where}: {first['msg']}", code="E101"
        ) from None


def variables_of(options: ExportOptions) -> list[str]:
    """The variables of the request, as a list.

    Parameters
    ----------
    options : ExportOptions
        Export request. From `runs.export.check` or `runs.export.options_of`.

    Returns
    -------
    list[str]
        Names of the variables.
    """
    return [options.variable] if isinstance(options.variable, str) else list(options.variable)


def variable_names(registry: Changes | None = None) -> list[str]:
    """Every name a request may ask for, old names included.

    Parameters
    ----------
    registry : Changes | None, optional
        Conversions of the run, None for the installed ones. Set in `runs.export.check`.

    Returns
    -------
    list[str]
        Sorted names.
    """
    registry = registry or changes()
    rasters = [f"{RASTER_PREFIX}{name}" for name in STORED_RASTERS]
    names = [*FIELDS, *TABLES, *LAYERS, *SERIES, *rasters, MESH, RUN, INPUTS]
    known = {*names, *(c.old for c in registry.conversions if c.new)}
    return sorted(known)


def kind_of(variable: str, registry: Changes | None = None) -> str:
    """`field`, `series`, `table`, `layer`, `raster` or `mesh`, '' when unknown.

    Parameters
    ----------
    variable : str
        Name asked by a request.
    registry : Changes | None, optional
        Conversions of the run, None for the installed ones. From `Run.changes` or set in
        `runs.export.check`.

    Returns
    -------
    str
        Kind of the variable, `run` for the run itself, empty when unknown.
    """
    registry = registry or changes()
    if variable == MESH:
        return "mesh"
    if variable in (RUN, INPUTS):
        return variable
    if variable.startswith(RASTER_PREFIX):
        return "raster"
    current = registry.current("field", variable)
    if current in FIELDS or current in SERIES:
        return "field" if current in FIELDS else "series"
    current = registry.current("table", variable)
    if current in LAYERS:
        return "layer"
    return "table" if current in TABLES else ""


# -- checks before anything is written -----------------------------------------------------

_FIXED = ("time", "period", "space", "every", "statistic", "layer")
_REFUSED: dict[str, tuple[str, tuple[str, ...]]] = {
    "series": ("is a series, it has no cells", ("space", "layer")),
    "table": ("is a table and exports as it is", ("space", "every", "statistic", "layer")),
    "mesh": ("is the mesh, it has no cells to reduce", _FIXED),
    "run": ("is the run itself, it only describes it", _FIXED),
    "inputs": ("copies whole files", (*_FIXED, "file", "crs", "resolution")),
    "layer": ("is a fixed layer of the catchment", _FIXED),
    "raster": ("is a terrain raster on its own pixels", (*_FIXED, "resolution")),
}
"""Per kind: what it is, and the keys of a request it cannot honour."""


def _refused(message: str) -> ConfigError:
    """Build the refusal of an export request.

    Parameters
    ----------
    message : str
        What is wrong and what to do.

    Returns
    -------
    ConfigError
        Error with the code E101.
    """
    return ConfigError(message, code="E101")


def check(
    options: ExportOptions | dict[str, Any],
    root: Path | None = None,
    registry: Changes | None = None,
    rasters: list[str] | None = None,
) -> ExportOptions:
    """Refuse everything that is known without the results, before any solve.

    `root` is the project root, where a relative zone `path` is read (the current folder
    when not given). `registry` holds the conversions of the run, so an old name is
    accepted. `rasters` are the `terrain/<name>` the run holds (every possible one when
    not given).

    Parameters
    ----------
    options : ExportOptions | dict[str, Any]
        Export request.
    root : Path | None, optional
        Project root, where a relative zone `path` is read, the current folder when None. From
        `Run.path` or set in `config.load.project_of`.
    registry : Changes | None, optional
        Conversions of the run, so an old name is accepted. From `Run.changes`.
    rasters : list[str] | None, optional
        `terrain/<name>` rasters the run holds, every possible one when None. From
        `runs.export._rasters_of`.

    Returns
    -------
    ExportOptions
        The request as an `ExportOptions`.
    """
    o = options_of(options)
    registry = registry or changes()
    names = variables_of(o)
    kinds = _kinds_of(names, registry, rasters)
    if len(set(kinds.values())) > 1:
        raise _refused(
            f"the variables {names} do not hold the same kind "
            f"({', '.join(f'{n}: {k}' for n, k in kinds.items())}): split the request, one "
            "format writes one kind"
        )
    kind = next(iter(kinds.values()))
    if kind in _REFUSED:
        why, keys = _REFUSED[kind]
        given = [k for k in keys if getattr(o, k) not in (None, "mean")]
        if given:
            raise _refused(f"{names[0]} {why}: drop {', '.join(given)}")
    if o.solute is not None and kind != "field":
        raise _refused(f"{names[0]} is a {kind}, it has no solute: drop solute")
    format_name = _format_of(o, registry)
    _check_the_format(o, format_name, kind, len(names))
    if kind == "field":
        for name in names:
            _check_the_statistic(o, registry.current("field", name))
        shapes = [FIELDS[registry.current("field", name)].shape for name in names]
        if o.layer is not None and not any("layer" in DIMENSIONS[s] for s in shapes):
            raise _refused(f"{', '.join(names)}: no layer, the axes are {', '.join(shapes)}")
    if kind == "series" and o.statistic == "sum":
        for name in names:
            _check_the_sum(name, SERIES[registry.current("field", name)].units)
    if isinstance(o.space, ZoneOptions):
        path = _zone_path(o.space, root or Path.cwd())
        if not path.is_file():
            raise _refused(
                f"no zone file at {path}: give the polygons of the zones with "
                "space = { path = ..., zone_id = ... }"
            )
    for target in o.deliver_to or ():
        without_password(target)
        scheme = target.split("://", 1)[0] if "://" in target else ""
        if scheme not in ("", "ftp", "ftps", "sftp"):
            raise _refused(
                f"deliver_to {target!r} is not a destination an export checks: a local folder "
                "or file, or an ftp://, ftps:// or sftp:// address"
            )
    return o


def _kinds_of(names: list[str], registry: Changes, rasters: list[str] | None) -> dict[str, str]:
    """The kind of each variable; an unknown one is refused with what was meant.

    Parameters
    ----------
    names : list[str]
        Names of the variables. From `runs.export.variables_of`.
    registry : Changes
        Conversions of the run. Set in `runs.export.check`.
    rasters : list[str] | None
        `terrain/<name>` rasters the run holds, every possible one when None. From
        `runs.export._rasters_of`.

    Returns
    -------
    dict[str, str]
        Kind of each variable, by name.
    """
    if rasters is None:
        rasters = [f"{RASTER_PREFIX}{name}" for name in STORED_RASTERS]
    known = variable_names(registry)
    kinds = {}
    for name in names:
        if name.startswith(RASTER_PREFIX) and name not in rasters:
            has = ", ".join(rasters) or "none"
            raise _refused(f"no terrain raster {name!r}, there is: {has}")
        if name not in known and name not in rasters:
            raise _refused(
                f"unknown variable {name!r}{nearest(name, known)}; a request names a field, "
                "a table, a series, a layer, a raster or 'mesh'"
            )
        kinds[name] = kind_of(name, registry)
    return kinds


def _check_the_format(options: ExportOptions, format_name: str, kind: str, count: int) -> None:
    """Refuse a format that cannot hold what the request asks of it.

    Parameters
    ----------
    options : ExportOptions
        Export request. From `runs.export.options_of`.
    format_name : str
        Name of the format in `FORMATS`. From `runs.export._format_of`.
    kind : str
        Kind of the variables. Set in `runs.export.check`.
    count : int
        Number of variables. Set in `runs.export.check`.
    """
    writer = FORMATS[format_name]
    # a field with `space` reduces to one value per zone or station: a series
    reduced_kind = "series" if kind == "field" and options.space is not None else kind
    name = variables_of(options)[0]
    if reduced_kind not in writer.writes:
        raise _refused(
            f"the format {format_name!r} holds {', '.join(writer.writes)}, not a "
            f"{reduced_kind}: {name} is a {kind}"
            + (" reduced over space" if reduced_kind != kind else "")
        )
    if count > 1 and options.file is not None and not writer.together:
        raise _refused(
            f"file {options.file} is one file and {format_name!r} holds one variable per "
            "file: give folder, or write a NetCDF or a GeoPackage"
        )
    if options.crs is not None and reduced_kind not in writer.reprojects:
        raise _refused(
            f"the format {format_name!r} does not reproject a {reduced_kind}: drop crs, or "
            "write a raster or a vector format"
        )
    if options.resolution is not None and format_name != "geotiff":
        raise _refused(
            f"resolution is the pixel size of a GeoTIFF, the format {format_name!r} has no pixel"
        )
    if "nodata" in options.model_fields_set and format_name != "geotiff":
        raise _refused(f"nodata is the fill of a GeoTIFF, the format {format_name!r} has none")


def _format_of(options: ExportOptions, registry: Changes) -> str:
    """`format`, else the extension of `file`, else the default of the kind.

    Parameters
    ----------
    options : ExportOptions
        Export request. From `runs.export.check` or `runs.export.options_of`.
    registry : Changes
        Conversions of the run. From `Run.changes` or set in `runs.export.check`.

    Returns
    -------
    str
        Name of the format.
    """
    formats = ", ".join(FORMATS)
    if options.format == "rocrate":
        raise _refused("the RO-Crate of a run is written by the publish step, not by an export")
    if options.format is not None:
        if options.format not in FORMATS:
            annex = ""
            if kind_of(variables_of(options)[0], registry) == RUN:
                annex = (
                    "; the formats that describe the run itself come with the annex "
                    "hydromodpy_annex"
                )
            raise _refused(
                f"unknown format {options.format!r}{nearest(options.format, FORMATS)}{annex}"
            )
        return options.format
    if options.file is not None and options.file.suffix:
        suffix = options.file.suffix.lower()
        for name, writer in FORMATS.items():
            if writer.suffix == suffix:
                return name
        raise _refused(
            f"no format writes a {suffix} file{nearest(suffix[1:], FORMATS)}; the formats "
            f"are {formats}"
        )
    kind = kind_of(variables_of(options)[0], registry)
    if kind == RUN:
        holders = sorted(name for name, writer in FORMATS.items() if RUN in writer.writes)
        raise _refused(
            f"variable 'run' is the run itself, only a metadata format describes it: the "
            f"formats that hold it ({', '.join(holders) if holders else 'none installed'}) "
            "come with the annex hydromodpy_annex, set format to one of them"
        )
    return DEFAULTS["series" if kind == "field" and options.space is not None else kind]


def _check_the_statistic(options: ExportOptions, name: str) -> None:
    """Refuse a reduction that means nothing for the field `name`, before any solve.

    Parameters
    ----------
    options : ExportOptions
        Export request. From `runs.export.options_of`.
    name : str
        Name of the field. From `Changes.current`.
    """
    spec = FIELDS[name]
    if spec.reduction == "none" and options.space is not None:
        raise _refused(
            f"{name} reduces over neither space nor time (a {spec.quantity}): export it "
            "without space"
        )
    if options.statistic != "sum":
        return
    if options.space is not None and spec.reduction != "sum":
        raise _refused(
            f"a sum of {name} over space is not a total: {name} is a {spec.quantity} in "
            f"{spec.units}, and statistic = 'sum' over cells only holds for an extensive field "
            "(a flux per cell)"
        )
    _check_the_sum(name, spec.units)


def _check_the_sum(name: str, units: str) -> None:
    """Refuse a sum over time of what is no rate.

    Parameters
    ----------
    name : str
        Name of the variable. From `Changes.current` or set in `runs.export.check`.
    units : str
        Unit of the variable.
    """
    if RATE.match(units) is None:
        raise _refused(
            f"a sum of {name} over time is not a volume: {units} is not a rate per "
            "second, and only a rate (s-1) sums into a total over the periods; use mean, "
            "min, max, median or a quantile"
        )


# -- what a run holds ------------------------------------------------------------------------


def _rasters_of(run: Run) -> list[str]:
    """The `terrain/<name>` rasters of the field store of the run.

    Parameters
    ----------
    run : Run
        Run to read.

    Returns
    -------
    list[str]
        Sorted `terrain/<name>` rasters of the field store.
    """
    folder = run.path / "fields.zarr" / "terrain"
    return sorted(f"{RASTER_PREFIX}{p.name}" for p in folder.glob("*") if p.is_dir())


def available(run: Run) -> pd.DataFrame:
    """One row per variable the run gives, for `hmp export <run> --list`.

    Parameters
    ----------
    run : Run
        Run to read. From `api.verbs.run_of`.

    Returns
    -------
    pd.DataFrame
        Table with the columns `name`, `kind`, `units`, `source` and `dimensions`.
    """
    rows = [
        (row.field, "field", row.units, row.source, row.dimensions)
        for row in run.fields().itertuples()
    ]
    for name in run.tables():
        if name in LAYERS:
            rows.append((name, "layer", "", "stored", "features"))
        else:
            rows.append((name, "table", "see the columns", "stored", "rows"))
    if "timeseries" in run.tables():
        units = run.table("timeseries").groupby("variable")["unit"].first()
        rows += [(name, "series", unit, "stored", "time") for name, unit in units.items()]
    rows += [(name, "raster", "", "stored", "y, x") for name in _rasters_of(run)]
    if "node_x" in run.dataset():
        rows.append((MESH, "mesh", "m", "stored", "node, edge, face"))
    rows.append((RUN, "run", "", "the run itself", "folder"))
    if run.provenance()["inputs"]:
        rows.append((INPUTS, "inputs", "", "the files it read", "files"))
    return pd.DataFrame(rows, columns=["name", "kind", "units", "source", "dimensions"])


# -- the reduction ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Selection:
    """The periods a request selects, among those of the run.

    Parameters
    ----------
    indices : np.ndarray
        Selected periods.
    bounds : np.ndarray
        Start and end of every period of the run, shape (periods, 2), in epoch seconds.
    """

    indices: np.ndarray  # the selected periods
    bounds: np.ndarray  # (every period, 2), epoch seconds

    @property
    def lengths(self) -> np.ndarray:
        """Length of every period of the run, s."""
        return (self.bounds[:, 1] - self.bounds[:, 0]).astype(float)

    @property
    def ends(self) -> np.ndarray:
        """End of every period of the run, datetime64[s]."""
        return self.bounds[:, 1].astype("datetime64[s]")


def _statistic_of(values: np.ndarray, weights: np.ndarray, statistic: str, axis: int) -> np.ndarray:
    """One statistic of `values` along `axis`, weighted by `weights`, one per slice.

    The weights are period lengths (s) over time, cell areas times zone shares over space.
    NaN never weighs: `mean` drops it from both sums, `sum` counts it as 0, `min` and
    `max` skip it, a quantile sorts it last.

    Parameters
    ----------
    values : np.ndarray
        Values to reduce, NaN never weighs.
    weights : np.ndarray
        Weight of each position along `axis`, such as period lengths in s or cell areas times zone
        shares. From `Selection.lengths` or set in `runs.export.reduce`.
    statistic : str
        `mean`, `min`, `max`, `sum`, `median` or a quantile like `p10`.
    axis : int
        Axis that is reduced.

    Returns
    -------
    np.ndarray
        One value per slice.
    """
    v = np.asarray(values, dtype=float)
    shape = [1] * v.ndim
    shape[axis] = -1
    w = np.asarray(weights, dtype=float).reshape(shape)
    mask = ~np.isnan(v)
    ww = np.where(mask, w, 0.0)
    if statistic == "sum":
        return np.nansum(v * w, axis=axis)
    if statistic == "mean":
        den = ww.sum(axis=axis)
        with np.errstate(invalid="ignore", divide="ignore"):
            out = np.where(mask, v, 0.0) * ww
            return np.where(den > 0, out.sum(axis=axis) / den, np.nan)
    if statistic in ("min", "max"):
        lowest = statistic == "min"
        filled = np.where(mask, v, np.inf if lowest else -np.inf)
        out = filled.min(axis=axis) if lowest else filled.max(axis=axis)
        return np.where(mask.any(axis=axis), out, np.nan)
    p = 0.5 if statistic == "median" else float(QUANTILE.match(statistic).group(1)) / 100.0
    order = np.argsort(v, axis=axis, kind="stable")  # NaN sorts last
    sorted_v = np.take_along_axis(v, order, axis)
    cumulative = np.cumsum(np.take_along_axis(ww, order, axis), axis=axis)
    total = cumulative.take([-1], axis=axis)
    index = (cumulative >= p * total).argmax(axis=axis, keepdims=True)
    out = np.take_along_axis(sorted_v, index, axis=axis)
    return np.where(total > 0, out, np.nan).squeeze(axis=axis)


def _unit_of(unit: str, statistic: str) -> str:
    """The unit of a reduction: a rate summed over time becomes a total, `m3 s-1` -> `m3`.

    Parameters
    ----------
    unit : str
        Unit of the values.
    statistic : str
        Statistic of the reduction.

    Returns
    -------
    str
        Unit of the result.
    """
    rate = RATE.match(unit) if statistic == "sum" else None
    return rate.group(1) if rate else unit


def _label_of(end: np.datetime64) -> str:
    """The date of an instant at midnight, else the full ISO stamp.

    Parameters
    ----------
    end : np.datetime64
        End of a period. From `Selection.ends`.

    Returns
    -------
    str
        Label of the period.
    """
    stamp = pd.Timestamp(end)
    return stamp.date().isoformat() if stamp == stamp.normalize() else stamp.isoformat()


def _groups(every: str | None, selection: Selection) -> list[tuple[str, np.ndarray]]:
    """The output steps: (label, the periods of the run it holds).

    Parameters
    ----------
    every : str | None
        `month`, `year`, `run`, None to keep each period.
    selection : Selection
        Selected periods of the run.

    Returns
    -------
    list[tuple[str, np.ndarray]]
        (label, periods) of each output step.
    """
    if every is None:
        return [(_label_of(selection.ends[i]), np.asarray([i])) for i in selection.indices]
    positions: dict[str, list[int]] = {}
    width = {"month": "M", "year": "Y"}.get(every)
    for i in selection.indices:
        last = np.datetime64(int(selection.bounds[i, 1]) - 1, "s")
        label = "run" if width is None else str(last.astype(f"datetime64[{width}]"))
        positions.setdefault(label, []).append(int(i))
    return [(label, np.asarray(periods)) for label, periods in positions.items()]


def _output_of(groups, selection: Selection) -> dict[str, Any]:
    """The labels and the end instants of the output steps.

    Parameters
    ----------
    groups : list
        (label, periods) of each output step, from `runs.export._groups`.
    selection : Selection
        Selected periods of the run.

    Returns
    -------
    dict[str, Any]
        `labels` and `times`, the end of the last period of each step.
    """
    return {
        "labels": tuple(label for label, _ in groups),
        "times": selection.ends[[periods[-1] for _, periods in groups]],
    }


def reduce(
    field: xr.DataArray,
    grid: Grid,
    *,
    variable: str,
    statistic: str,
    every: str | None,
    selection: Selection,
    space: str = "cells",
    shares: dict[str, np.ndarray] | None = None,
    stations: pd.DataFrame | None = None,
    geometry=None,
) -> Reduced:
    """Reduce a field over space, then over time (equations in the module docstring).

    `field` has a time axis over every period and is already cut to one layer when the
    request names one. `space` names what was asked: "cells" keeps the mesh, "points"
    reads the cells of `stations`, anything else weighs the cells by each of `shares`.

    Parameters
    ----------
    field : xr.DataArray
        Field with a time axis over every period, already cut to one layer when the request names
        one.
    grid : Grid
        Grid of the run.
    variable : str
        Name of the field in `FIELDS`.
    statistic : str
        Statistic over time, and over the cells of an intensive field.
    every : str | None
        `month`, `year`, `run`, None to keep each period.
    selection : Selection
        Selected periods of the run.
    space : str, optional
        "cells" keeps the mesh, "points" reads the cells of `stations`, anything else weighs the
        cells by each of `shares`.
    shares : dict[str, np.ndarray] | None, optional
        Share of each cell in each zone, by zone.
    stations : pd.DataFrame | None, optional
        Stations with the columns `station_id` and `face`, a negative face for one outside the mesh.
    geometry : GeoDataFrame, optional
        Polygons of the zones, None without them.

    Returns
    -------
    Reduced
        Field over the mesh, or series per zone or station.
    """
    import xarray as xr

    spec = FIELDS[variable]
    groups = _groups(every, selection)
    lengths = selection.lengths
    common = {
        "variable": variable,
        "units": _unit_of(spec.units, statistic),
        "statistic": statistic,
        "space": space,
        "one_instant": every is None,
        **_output_of(groups, selection),
    }
    values = np.asarray(field.isel(time=selection.indices).values, dtype=float)
    # rows of `values` are the selected periods, in order
    at = [(label, np.searchsorted(selection.indices, t), lengths[t]) for label, t in groups]

    if space == "cells":
        out = np.stack([_statistic_of(values[k], w, statistic, axis=0) for _, k, w in at])
        dims = [d for d in field.dims if d != "time"]
        coords = {"time": common["times"], **{d: field[d] for d in dims}}
        data = xr.DataArray(out, dims=["time", *dims], coords=coords)
        return Reduced("field", data=data, **common)

    # -- over space: one value per period and per zone or station ---------------------------
    if space == "points":
        faces = np.asarray(stations["face"], dtype=np.int64)
        per_period = np.where(faces >= 0, values[:, np.clip(faces, 0, None)], np.nan)
        id_column, ids = "station_id", [str(s) for s in stations["station_id"]]
    else:
        area = np.asarray(grid.area, dtype=float)
        columns = []
        for share in shares.values():
            if spec.reduction == "sum":
                columns.append(_statistic_of(values, share, "sum", axis=1))
            else:
                columns.append(_statistic_of(values, area * share, statistic, axis=1))
        per_period = np.stack(columns, axis=1)  # (t, zone)
        id_column, ids = "zone_id", list(shares)

    # -- over time: one value per group and per zone or station -----------------------------
    rows = [
        (name, label, float(_statistic_of(per_period[k, z], w, statistic, axis=0)))
        for z, name in enumerate(ids)
        for label, k, w in at
    ]
    frame = pd.DataFrame(rows, columns=[id_column, "time", variable])
    return Reduced("series", data=frame, geometry=geometry, **common)


# -- the export -------------------------------------------------------------------------------


def export(
    run: Run,
    options: ExportOptions | dict[str, Any],
    call: Call | None = None,
    *,
    undelivered: list[Exception] | None = None,
) -> list[Path]:
    """Write what one export request asks of a run, and return the files written.

    Each variable is read and reduced, then written under `<run>/exports/`, all in one
    file when `file` names it and the format holds several. An existing file is replaced
    and `exports/index.json` lists the request. `deliver_to` then sends the files, a local
    folder being read from the root of the project, within the bounds of `call`. A delivery that
    fails is raised, or collected in `undelivered` when given, so the caller can go on.

    Parameters
    ----------
    run : Run
        Run to export.
    options : ExportOptions | dict[str, Any]
        Export request.
    call : Call | None, optional
        Bounds of the delivery. From `Prepared.call` or set in `pipeline.run.run`.
    undelivered : list[Exception] | None, optional
        List that collects the failed deliveries, None to raise the first one. Set in
        `pipeline.run.record_solved` or `pipeline.run.run`.

    Returns
    -------
    list[Path]
        Files written.
    """
    root = run.path.parent.parent
    o = check(options, root, run.changes, _rasters_of(run))
    format_name = _format_of(o, run.changes)
    writer = FORMATS[format_name]
    folder, target = _destination(run, o, writer)
    # a run that stopped before its mesh still gives its layers, its rasters and its tables
    of_cells = {kind_of(name, run.changes) for name in variables_of(o)} & {"field", "mesh"}
    grid = run.grid() if of_cells or "node_x" in run.dataset() else None
    selection = _selection_of(run, o.time, o.period)
    conversions: list[dict[str, str]] = []
    parts = []
    for name in variables_of(o):
        kind = kind_of(name, run.changes)
        document = "table" if kind in ("table", "layer") else "field"
        current = run.changes.current(document, name)
        if current != name:
            conversions.append({"document": document, "old": name, "new": current})
        parts.append(_reduce_one(run, o, kind, current, format_name, grid, selection))
    batches = [tuple(parts)] if target and writer.together else [(part,) for part in parts]
    written: list[Path] = []
    for batch in batches:
        context = WriteContext(
            run, grid, batch, folder, target, writer, o.crs, o.resolution, o.nodata, o.max_pixels
        )
        written += writer.function(context)
    _record(run, o, written, conversions)
    for target in o.deliver_to or ():
        try:
            deliver(
                written,
                _address_of(target, run),
                call=call,
                tries=o.delivery_tries,
                wait_s=o.delivery_wait,
            )
        except (HmpError, OSError) as error:
            if undelivered is None:
                raise
            warn(str(error))  # said now, whatever fails after
            undelivered.append(error)
    return written


def _address_of(target: str, run: Run) -> str:
    """Give the full address of a destination for a run.

    Parameters
    ----------
    target : str
        Destination as written. From `ExportOptions.deliver_to`.
    run : Run
        Run whose files are sent.

    Returns
    -------
    str
        Address, a local folder being read from the root of the project.
    """
    # the windows of a chain write files of the same name, so each one has its folder there
    place = f"{target.rstrip('/')}/{run.name}" if run.provenance()["chain"] else target
    return place if "://" in place else str(run.path.parent.parent / Path(place).expanduser())


def check_destinations(targets: Iterable[str], root: Path, call: Call | None) -> None:
    """Refuse a destination that would not take its files, before anything is computed.

    Each address is asked once: see `runs.deliver.check_destination`.

    Parameters
    ----------
    targets : Iterable[str]
        Destinations as written, from `runs.export.targets_of`.
    root : Path
        Folder of the project, where a relative folder is read from. From `Call.root`.
    call : Call | None
        Bounds of the delivery, None for no limit.
    """
    for target in dict.fromkeys(targets):
        place = target if "://" in target else Path(root) / Path(target).expanduser()
        check_destination(place, call=call)


def targets_of(requests: Iterable[ExportOptions]) -> list[str]:
    """Give the destinations of export requests, in their order.

    Parameters
    ----------
    requests : Iterable[ExportOptions]
        Export requests of a project. From `ProjectBase.export`.

    Returns
    -------
    list[str]
        Destinations as written, one twice when two requests name it.
    """
    return [target for request in requests for target in request.deliver_to or ()]


def deliver_again(run: Run, call: Call | None = None) -> pd.DataFrame:
    """Send the exports of a run that did not reach their destination, or changed since.

    `exports/index.json` says what was to be sent and where, and `published.jsonl` what arrived.
    A file that arrived and did not change is not sent.

    Parameters
    ----------
    run : Run
        Run whose exports are sent.
    call : Call | None, optional
        Bounds of the delivery, None for no limit.

    Returns
    -------
    pd.DataFrame
        One row per file and address: `file`, `to` and `state`, which is `sent`, `already there` or
        the reason of the failure.

    Raises
    ------
    NotFoundError
        When no export of the run names a destination.
    """
    index = run.path / EXPORTS_DIR / "index.json"
    entries = read_document(index, INDEX).get("exports", []) if index.is_file() else []
    arrived, rows, last = delivered(run.path), [], {}
    for entry in entries:  # two files of one name overwrite each other there: the last one stays
        for target in options_of(entry["request"]).deliver_to or ():
            to = _address_of(target, run)
            last |= {(Path(held["path"]).name, to): held["path"] for held in entry["files"]}
    for entry in entries:
        request = options_of(entry["request"])
        for target in request.deliver_to or ():
            to = _address_of(target, run)
            for held in entry["files"]:
                file = run.path / held["path"]
                state, kept = "sent", last[file.name, to]
                if held["path"] != kept:
                    state = f"not sent, {kept} has the same name there"
                elif file.is_file() and arrived.get((file.name, to)) == sha256_file(file):
                    state = "already there"
                else:
                    try:
                        deliver(
                            file,
                            to,
                            call=call,
                            tries=request.delivery_tries,
                            wait_s=request.delivery_wait,
                        )
                    except (HmpError, OSError) as error:
                        state = str(error)
                rows.append((held["path"], to, state))
    if not rows:
        raise NotFoundError(
            f"no export of {run.name} names a destination, give one with --deliver-to", code="E002"
        )
    return pd.DataFrame(rows, columns=["file", "to", "state"])


def reaches(run: Run, time: Any = None, period: Any = None) -> bool:
    """Whether a time or a period falls in the run, one window of a long one.

    Parameters
    ----------
    run : Run
        Run, one window of a long one.
    time : Any, optional
        Date of a period, "first" or "last", None for no time.
    period : Any, optional
        Two dates, None for no period.

    Returns
    -------
    bool
        True when the time or the period falls in the run.
    """
    try:
        _selection_of(run, time, period)
    except (ConfigError, NotFoundError):
        return False
    return True


def _selection_of(run: Run, time: Any, period: Any) -> Selection:
    """The periods `time` or `period` select, every one when neither is given.

    Parameters
    ----------
    run : Run
        Run to read.
    time : Any
        Date of a period, "first" or "last", None for no time.
    period : Any
        Two dates, a last day without a time taken whole, None for no period.

    Returns
    -------
    Selection
        Selected periods, every one when neither is given.
    """
    data = run.dataset()
    if "time_bounds" not in data:
        if time is not None or period is not None:
            raise NotFoundError(f"{run.name} has no date, nothing was solved", code="E002")
        return Selection(np.arange(0), np.empty((0, 2), dtype=np.int64))
    bounds = _epoch(data["time_bounds"].values)
    ends = bounds[:, 1].astype("datetime64[s]")
    indices = np.arange(len(ends))
    if time is not None:
        indices = np.asarray([run.period(time)])
    elif period is not None:
        first, last = (_stamp(value) for value in period)
        if ":" not in str(period[1]):  # a last day without a time is taken whole
            last += 86_400 - 1
        indices = np.flatnonzero((bounds[:, 1] > first) & (bounds[:, 0] <= last))
        if indices.size == 0:
            raise _refused(
                f"the period {period} overlaps no period of {run.name}, which runs "
                f"from {ends[0]} to {ends[-1]}"
            )
    return Selection(indices, bounds)


def _epoch(values: np.ndarray) -> np.ndarray:
    """Epoch seconds of a stored time axis, decoded to datetime64 or kept as int64.

    Parameters
    ----------
    values : np.ndarray
        Stored time axis, datetime64 or int64. From `Run.dataset`.

    Returns
    -------
    np.ndarray
        Epoch seconds.
    """
    array = np.asarray(values)
    if np.issubdtype(array.dtype, np.datetime64):
        array = array.astype("datetime64[s]")
    return array.astype("int64")


def _stamp(value) -> int:
    """A date of the request as epoch seconds.

    Parameters
    ----------
    value : str | date
        Date of the request. Set in `runs.export._selection_of`.

    Returns
    -------
    int
        Epoch seconds.
    """
    stamp = pd.Timestamp(value)
    if stamp.tzinfo is not None:
        stamp = stamp.tz_convert("UTC").tz_localize(None)
    return int(stamp.to_datetime64().astype("datetime64[s]").astype("int64"))


def _reduce_one(
    run: Run,
    options: ExportOptions,
    kind: str,
    name: str,
    format_name: str,
    grid: Grid,
    selection: Selection,
) -> Reduced:
    """Read one variable of the request and reduce it.

    Parameters
    ----------
    run : Run
        Run to read.
    options : ExportOptions
        Export request. From `runs.export.check`.
    kind : str
        Kind of the variable. From `runs.export.kind_of`.
    name : str
        Name of the variable today. From `Changes.current`.
    format_name : str
        Name of the format in `FORMATS`. From `runs.export._format_of`.
    grid : Grid
        Grid of the run. From `Run.grid`.
    selection : Selection
        Selected periods of the run. From `runs.export._selection_of`.

    Returns
    -------
    Reduced
        Variable read and reduced.
    """
    if kind == "mesh":
        return Reduced("mesh", MESH, units="m")
    if kind == "run":
        return Reduced("run", RUN, name=run.name)
    if kind == "inputs":
        return Reduced("inputs", INPUTS)
    if kind == "raster":
        return _read_raster(run, name)
    if kind == "layer":
        return Reduced("layer", name, _pathlines(run) if name == PATHLINES else run.table(name))
    if kind == "table":
        return Reduced("table", name, _rows_of(run, options, name, selection))
    if kind == "series":
        return _reduce_series(run, options, name, selection)
    return _reduce_field(run, options, name, format_name, grid, selection)


def _read_raster(run: Run, name: str) -> Reduced:
    """One terrain raster on its own pixels, NaN where it holds no data.

    Parameters
    ----------
    run : Run
        Run to read.
    name : str
        Name of the raster, with the `terrain/` prefix. From `Changes.current`.

    Returns
    -------
    Reduced
        Raster with its transform and CRS, NaN where it holds no data.
    """
    name = name.removeprefix(RASTER_PREFIX)
    raster = run.raster(name)
    values = np.array(raster.values, dtype=float)
    values[values == raster.nodata] = np.nan
    content = {"values": values, "transform": raster.transform, "crs": raster.crs}
    return Reduced("raster", RASTER_PREFIX + name, content, name=name)


def _rows_of(run: Run, options: ExportOptions, name: str, selection: Selection) -> pd.DataFrame:
    """A table of the run, cut to the selected periods by its `timestep` or its dates.

    Parameters
    ----------
    run : Run
        Run to read.
    options : ExportOptions
        Export request. From `runs.export.check`.
    name : str
        Name of the table. From `Changes.current`.
    selection : Selection
        Selected periods of the run. From `runs.export._selection_of`.

    Returns
    -------
    pd.DataFrame
        Rows of the selected periods, the whole table without time nor period.
    """
    frame = run.table(name)
    if options.time is None and options.period is None:
        return frame
    if "timestep" in frame.columns:
        return frame[frame["timestep"].isin(selection.indices)]
    if "time" in frame.columns and pd.api.types.is_datetime64_any_dtype(frame["time"]):
        stamps = pd.to_datetime(frame["time"], utc=True).dt.tz_localize(None)
        seconds = stamps.to_numpy("datetime64[s]").astype("int64")
        period = np.searchsorted(selection.bounds[:, 1], seconds, side="right")
        kept = np.isin(period, selection.indices) & (seconds >= selection.bounds[0, 0])
        return frame[kept]
    raise _refused(f"the table {name} has no dates: drop time and period")


def _pathlines(run: Run) -> gpd.GeoDataFrame:
    """One line per particle of `particle_tracks`, with its travel time [s] and its last status.

    A particle that never moved has no line, so it is left out.

    Parameters
    ----------
    run : Run
        Run to read.

    Returns
    -------
    gpd.GeoDataFrame
        One line per particle that moved, with its travel time in s and its last status.
    """
    import geopandas as gpd
    import shapely

    rows = run.table("particle_tracks").sort_values(["transport", "particle", "step"])
    by = rows.groupby(["transport", "particle"])
    rows = rows[by["step"].transform("size") > 1]
    by = rows.groupby(["transport", "particle"])
    frame = by.agg(first=("time", "first"), last=("time", "last"), status=("status", "last"))
    frame["travel_time"] = frame.pop("last") - frame.pop("first")
    lines = shapely.linestrings(rows[["x", "y", "z"]].to_numpy(), indices=by.ngroup().to_numpy())
    moved = (by[["x", "y", "z"]].max() > by[["x", "y", "z"]].min()).any(axis=1).to_numpy()
    return gpd.GeoDataFrame(frame[moved].reset_index(), geometry=lines[moved], crs=run.grid().crs)


def _zone_path(zones: ZoneOptions, root: Path) -> Path:
    """The zone file, a relative path read from the project root.

    Parameters
    ----------
    zones : ZoneOptions
        File of zones of the request. From `ExportOptions.space`.
    root : Path
        Folder a relative path is read from. From `Run.path` or set in `runs.export.check`.

    Returns
    -------
    Path
        Path of the zone file.
    """
    return zones.path if zones.path.is_absolute() else root / zones.path


def _zone_shares(run: Run, grid: Grid, space: ZoneOptions):
    """The share of each cell in each zone, and the zones as a GeoDataFrame.

    Parameters
    ----------
    run : Run
        Run whose project root reads a relative path.
    grid : Grid
        Grid of the run. From `Run.grid`.
    space : ZoneOptions
        File of zones of the request. From `ExportOptions.space`.

    Returns
    -------
    tuple
        Share of each cell in each zone by zone, and the zones as a GeoDataFrame.
    """
    import geopandas as gpd

    from hydromodpy.grid import cell_polygons
    from hydromodpy.mesh.cells import cell_area_fraction

    path = _zone_path(space, run.path.parent.parent)
    zones = gpd.read_file(path)
    if space.zone_id not in zones.columns:
        raise _refused(
            f"the zone file {path.name} has no column {space.zone_id!r}, its columns are "
            f"{', '.join(map(str, zones.columns))}"
        )
    polygons = cell_polygons(grid.vertices, grid.cells)
    ids = [str(z) for z in zones[space.zone_id]]
    shares = {
        zone: cell_area_fraction(grid, [shape], geometry_crs=zones.crs, polygons=polygons)
        for zone, shape in zip(ids, zones.geometry, strict=True)
    }
    geometry = gpd.GeoDataFrame({space.zone_id: ids}, geometry=list(zones.geometry), crs=zones.crs)
    return shares, geometry


def _reduce_field(
    run: Run,
    options: ExportOptions,
    name: str,
    format_name: str,
    grid: Grid,
    selection: Selection,
) -> Reduced:
    """Read one field of the run and reduce it as the request asks.

    Parameters
    ----------
    run : Run
        Run to read.
    options : ExportOptions
        Export request. From `runs.export.check`.
    name : str
        Name of the field today. From `Changes.current`.
    format_name : str
        Name of the format in `FORMATS`. From `runs.export._format_of`.
    grid : Grid
        Grid of the run. From `Run.grid`.
    selection : Selection
        Selected periods of the run. From `runs.export._selection_of`.

    Returns
    -------
    Reduced
        Field or series reduced as the request asks.

    Raises
    ------
    NotFoundError
        When `space` is "points" and the run has no stations table.
    """
    field = run.field(name, solute=options.solute)
    static = "time" not in field.dims
    if static:
        if options.time is not None or options.period is not None:
            raise _refused(f"{name} does not vary in time: drop time and period")
        if options.statistic == "sum" and options.space is None:
            raise _refused(f"{name} does not vary in time, it has no sum over time: use mean")
        # one nominal period of one second, so the reductions run unchanged
        last = selection.bounds[-1, 1] if len(selection.bounds) else 1  # nothing was solved
        selection = Selection(np.asarray([0]), np.asarray([[last - 1, last]]))
        field = field.expand_dims(time=selection.ends)
    if "layer" in field.dims:
        count = field.sizes["layer"]
        if options.layer is not None and options.layer >= count:
            raise _refused(
                f"layer = {options.layer} is out of range: {name} has {count} layers, "
                f"0 to {count - 1}"
            )
        if options.layer is not None or (count == 1 and format_name != "netcdf"):
            field = field.isel(layer=options.layer or 0)
        elif format_name != "netcdf" or options.space is not None:
            raise _refused(f"{name} has {count} layers: choose one with layer= for this request")
    extra: dict[str, Any] = {}
    if isinstance(options.space, ZoneOptions):
        extra["space"] = options.space.path.name
        extra["shares"], extra["geometry"] = _zone_shares(run, grid, options.space)
    elif options.space == "catchment":
        fraction = np.asarray(run.field("catchment_fraction").values, dtype=float)
        data = run.dataset()
        rule = data["descent_basin"].attrs["basin_rule"] if "descent_basin" in data else None
        if rule == "largest_basin":  # no outlet was delineated: the whole domain, as in the budgets
            fraction = (run.field("cell_activity").values > 0).any(axis=0).astype(float)
        extra = {"space": "catchment", "shares": {"catchment": fraction}}
    elif options.space == "points":
        if "stations" not in run.tables():
            raise NotFoundError(
                f"{run.name} has no stations table, space = 'points' needs one", code="E002"
            )
        extra = {"space": "points", "stations": run.table("stations")}
    reduced = reduce(
        field.transpose("time", ...),
        grid,
        variable=name,
        statistic=options.statistic,
        every=options.every,
        selection=selection,
        **extra,
    )
    stem = f"{name}_{solute_slug(options.solute)}" if options.solute else name
    return replace(reduced, static=static, name=stem)


def _reduce_series(run: Run, options: ExportOptions, name: str, selection: Selection) -> Reduced:
    """Reduce a series of the table `timeseries` over the selected periods.

    Parameters
    ----------
    run : Run
        Run to read.
    options : ExportOptions
        Export request. From `runs.export.check`.
    name : str
        Name of the series in the table `timeseries`. From `Changes.current`.
    selection : Selection
        Selected periods of the run. From `runs.export._selection_of`.

    Returns
    -------
    Reduced
        Series per station.

    Raises
    ------
    NotFoundError
        When the run has no series of this name.
    """
    frame = run.table("timeseries")
    rows = frame[frame["variable"] == name]
    if rows.empty:
        known = ", ".join(sorted(frame["variable"].unique())) or "none"
        raise NotFoundError(f"no series {name!r} in {run.name}, it has {known}", code="E002")
    groups = _groups(options.every, selection)
    label_of = {int(t): label for label, periods in groups for t in periods}
    rows = rows[rows["timestep"].isin(label_of)]
    if rows.empty:
        raise _refused(f"the series {name} has no value in the selected periods of {run.name}")
    lengths = selection.lengths
    out = []
    by = [rows["station_id"], rows["timestep"].map(label_of)]
    for (station, label), part in rows.groupby(by, sort=True):
        weights = lengths[part["timestep"].to_numpy()]
        value = _statistic_of(part["value"].to_numpy(float), weights, options.statistic, axis=0)
        unit = _unit_of(str(part["unit"].iloc[0]), options.statistic)
        out.append((station, label, float(value), unit))
    data = pd.DataFrame(out, columns=["station_id", "time", name, "unit"])
    return Reduced(
        "series",
        name,
        data,
        units=out[0][3],
        statistic=options.statistic,
        space="stations",
        one_instant=options.every is None,
        **_output_of(groups, selection),
    )


def _destination(run: Run, options: ExportOptions, writer: Format) -> tuple[Path, Path | None]:
    """The folder and the exact file of the request, both inside `<run>/exports/`.

    Parameters
    ----------
    run : Run
        Run whose `exports/` folder receives the files.
    options : ExportOptions
        Export request. From `runs.export.check`.
    writer : Format
        Format of the request, from `FORMATS`.

    Returns
    -------
    folder : Path
        Folder of the request.
    target : Path | None
        Exact file of the request, None without `file`.
    """
    for key in ("folder", "file"):
        given = getattr(options, key)
        if given is not None and (given.is_absolute() or ".." in given.parts):
            raise _refused(
                f"{key} {given} is read from <run>/{EXPORTS_DIR}/: give a relative {key} that "
                "stays inside it"
            )
    folder = run.path / EXPORTS_DIR / (options.folder or "")
    target = None
    if options.file is not None:
        target = folder / options.file
        if target.suffix.lower() != writer.suffix:
            raise _refused(
                f"file {options.file} names a {target.suffix or 'bare'} file but the request "
                f"writes {writer.suffix}"
            )
    (target.parent if target else folder).mkdir(parents=True, exist_ok=True)
    return folder, target


def _record(
    run: Run, options: ExportOptions, paths: list[Path], conversions: list[dict[str, str]]
) -> None:
    """List the request in `exports/index.json`, with the digest of its files and its date.

    Parameters
    ----------
    run : Run
        Run to read.
    options : ExportOptions
        Export request. From `runs.export.check`.
    paths : list[Path]
        Files written. Set in `runs.export.export`.
    conversions : list[dict[str, str]]
        Old names of the request with the names of today. Set in `runs.export.export`.
    """
    index = run.path / EXPORTS_DIR / "index.json"
    entries = read_document(index, INDEX).get("exports", []) if index.is_file() else []
    request = options.model_dump(mode="json")
    files = [
        {
            "path": path.relative_to(run.path).as_posix(),
            "sha256": sha256_file(path),
            "bytes": path.stat().st_size,
        }
        for path in paths
    ]
    entry = {"date": now(), "request": request, "conversions": conversions, "files": files}
    entries = [kept for kept in entries if kept.get("request") != request]
    write_document(index, {"exports": [*entries, entry]}, INDEX, str(FORMAT))
