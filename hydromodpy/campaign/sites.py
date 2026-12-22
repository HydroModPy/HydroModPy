"""A table of sites: one row per catchment, read from a file or made in a script.

A site is one row of a GeoDataFrame: `site` (unique, usable as a folder name), the
outlet, `gauge`, `area`, the polygon once the catchment is delineated, and any other
column the user adds. `values_of` says what one row sets in a project file: a column
known by its name binds alone (`site` -> `site.name`, the outlet -> `site.outlet`), a
column named like a dotted key of the project file sets this key (`model.K`), an empty
cell sets nothing, and the other columns are covariates that are only carried along.

The table reads from a CSV (coordinates by their usual names, the CRS of the file or
`crs=`), a GeoPackage or a GeoParquet, and writes back as GeoParquet, or as a
GeoPackage by the extension, with the unit of each known column and the study of the
project in its metadata.

Coordinates are metres in a projected CRS (or degrees for `longitude`/`latitude`);
areas are m2. A polygon cell is written to `<folder>/<site>.gpkg` when `values_of`
gives a `folder`, because `site.polygon` reads a file.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from hydromodpy.config.sites import DesignOptions
from hydromodpy.errors import ConfigError, NotFoundError
from hydromodpy.options import field_at, folder_name

SITE = "site"
"""The column that names a site; it must be unique and usable as a folder name."""

POINT_COLUMNS = (
    ("x_outlet", "y_outlet"),
    ("x", "y"),
    ("easting", "northing"),
    ("longitude", "latitude"),
)
"""The pairs of columns read as a point, the first found wins; the CRS says the unit."""

CAMPAIGN_COLUMNS = ("run", "status", "label", "error", "seconds", "catchment_area")
"""The columns a campaign writes in its table of results, which a sites table cannot use."""

OUTLET_COLUMNS = ("outlet", "x_outlet")
"""The columns that hold the outlet of a site, by name or as a pair."""

_VECTOR = (".gpkg", ".geojson", ".shp")
_PARQUET = (".parquet", ".geoparquet", ".pq")
TABLES = (".csv", *_VECTOR, *_PARQUET)
"""The files a sites table is read from, by their extension."""

UNITS = {
    "area": "m2",
    "x": "m",
    "y": "m",
    "x_outlet": "m",
    "y_outlet": "m",
    "easting": "m",
    "northing": "m",
}
"""The unit of each known column of a sites table, written in the metadata of `write`."""

SITES_SCHEMA = "hydromodpy.sites.v1"
"""The schema id written in the metadata of a sites table."""


# -- reading and checking a table -------------------------------------------------------------


def _as_geo(frame, crs: str | None, project_crs: str | None):
    """A (Geo)DataFrame as a GeoDataFrame: points are built from the coordinate columns.

    A table without coordinates stays a DataFrame: its values are pure values, and a
    CRS would name nothing. Columns of coordinates without a CRS are in the one of the project, and
    degrees of longitude and latitude are WGS 84.
    """
    import geopandas as gpd
    from shapely.geometry import Point

    frame = frame.reset_index(drop=True)
    if isinstance(frame, gpd.GeoDataFrame) and frame.geometry.name in frame.columns:
        if crs is not None:
            frame = frame.set_crs(crs, allow_override=True)
        return frame
    if "geometry" in frame.columns and frame["geometry"].dtype == object:
        from shapely import from_wkt

        return gpd.GeoDataFrame(
            frame.drop(columns=["geometry"]),
            geometry=[from_wkt(value) for value in frame["geometry"]],
            crs=crs,
        )
    for pair in POINT_COLUMNS:
        if all(column in frame.columns for column in pair):
            return gpd.GeoDataFrame(
                frame.drop(columns=list(pair)),
                geometry=[Point(x, y) for x, y in zip(frame[pair[0]], frame[pair[1]], strict=True)],
                crs=crs or ("EPSG:4326" if pair[0] == "longitude" else project_crs),
            )
    return frame


def read(path: Path | str, *, crs: str | None = None, project_crs: str | None = None):
    """Read a sites table: a CSV, a GeoPackage or a GeoParquet, and give its GeoDataFrame.

    A CSV holds coordinates by the usual names (`x`/`y`, `easting`/`northing`,
    `longitude`/`latitude`, or `x_outlet`/`y_outlet`); its CRS is `crs=`, because a CSV
    carries none. A GeoPackage or a GeoParquet carries its own, replaced by `crs=` when
    given. The table is checked by `table`, which says what `project_crs` does.
    """
    return table(_opened(path), crs=crs, project_crs=project_crs)


def read_results(path: Path | str):
    """The result table a campaign wrote, one row per case, so a site may be on several rows."""
    return _as_geo(_opened(path), None, None)


def _opened(path: Path | str):
    """The table of a file, as it is written."""
    path = Path(path).expanduser()
    suffix = path.suffix.lower()
    if suffix not in TABLES:
        raise ConfigError(
            f"{path} is a {suffix or 'suffixless'} file, a sites table is a .csv, a .gpkg "
            "or a .parquet",
            code="E101",
        )
    if not path.exists():
        raise ConfigError(f"there is no table {path}", code="E101")
    if suffix == ".csv":
        import pandas as pd

        return pd.read_csv(path, dtype={SITE: str})  # "001" is a name
    import geopandas as gpd

    return gpd.read_file(path) if suffix in _VECTOR else gpd.read_parquet(path)


def table(frame, *, crs: str | None = None, project_crs: str | None = None):
    """Check a (Geo)DataFrame made in Python and give it as the sites table.

    The `site` column is required, unique, and each name must be usable as a folder
    name. The table of results of a campaign is the sites table of the next one: what that
    campaign wrote in `CAMPAIGN_COLUMNS` is left out, and its parameters take their SI unit in the
    cell. Another table cannot use these names. A table that carries coordinates (a geometry, or an
    outlet pair) needs a CRS: the one of the frame, or `crs=`. `project_crs` is the CRS a project reads its outlet in: bare
    coordinates are taken in it, and a table in another CRS is projected to it.
    """
    import geopandas as gpd

    frame = _as_geo(frame, crs, project_crs)
    if SITE not in frame.columns:
        raise ConfigError(
            f"the sites table needs a {SITE!r} column, it has {', '.join(map(str, frame.columns))}",
            code="E101",
        )
    reserved = [name for name in CAMPAIGN_COLUMNS if name in frame.columns]
    if len(reserved) == len(CAMPAIGN_COLUMNS):
        frame = _with_si_units(frame).drop(columns=reserved)
    elif reserved:
        raise ConfigError(
            f"the sites table has a column {reserved[0]!r}, which the campaign writes over: rename "
            f"it, the reserved names are {', '.join(CAMPAIGN_COLUMNS)}",
            code="E101",
        )
    if any(_empty(v) for v in frame[SITE]):
        raise ConfigError("a row of the sites table has no site name, write one", code="E101")
    names = [str(v) for v in frame[SITE]]
    doubled = sorted({n for n in names if names.count(n) > 1})
    if doubled:
        raise ConfigError(
            f"the site {doubled[0]!r} is on {names.count(doubled[0])} rows, a site is one row",
            code="E101",
        )
    for name in names:
        try:
            folder_name(name)
        except ValueError as error:
            raise ConfigError(f"the site name {error}", code="E101") from None
    carries_coordinates = (
        isinstance(frame, gpd.GeoDataFrame)
        and frame.geometry.name in frame.columns
        and frame.geometry.notna().any()
    ) or any(all(c in frame.columns for c in pair) for pair in POINT_COLUMNS)
    if carries_coordinates and getattr(frame, "crs", None) is None:
        raise ConfigError(
            "the sites table carries coordinates but no CRS, pass crs= or read a file that "
            "carries one",
            code="E101",
        )
    if carries_coordinates and project_crs is not None and "site.crs" not in frame.columns:
        frame = frame.to_crs(project_crs)
    return frame


def _with_si_units(results):
    """The results of a campaign with the unit of each `model.` parameter written in its cell.

    A campaign writes its parameters in SI, and a bare number in a table is read in the `unit` of
    the project. With its unit in the cell, the value is the right one or it is refused.
    """
    from hydromodpy.figures.calibration import option_unit

    out = results.copy()
    for column in results.columns:
        unit = option_unit(str(column))
        if unit not in ("", "-"):
            out[column] = [None if _empty(v) else f"{float(v)!r} {unit}" for v in results[column]]
    return out


def write(sites, path: Path | str, *, study=None) -> Path:
    """Write a sites table: GeoParquet, or a GeoPackage by the `.gpkg` extension.

    The metadata carries the schema id, the unit of each known column and, when `study`
    (a `[study]` section) is given, its fields, so the table is findable on its own. The
    write is atomic: a look during a campaign never reads a half-written table.
    """
    import json
    import os

    import pyarrow as pa
    import pyarrow.parquet as pq

    path = Path(path).expanduser()
    suffix = path.suffix.lower()
    units = {c: u for c, u in UNITS.items() if c in sites.columns}
    geometry = getattr(sites, "geometry", None)
    if geometry is not None and geometry.name in sites.columns:
        units[geometry.name] = "m"
    footer = {b"hmp.schema": SITES_SCHEMA.encode()}
    footer |= {f"hmp.unit.{c}".encode(): u.encode() for c, u in units.items()}
    if study is not None:
        footer |= {
            f"hmp.study.{k}".encode(): str(v).encode()
            for k, v in study.model_dump(exclude_none=True).items()
        }
    path.parent.mkdir(parents=True, exist_ok=True)
    if suffix in (".parquet", ".geoparquet", ".pq"):
        tmp = path.with_suffix(path.suffix + ".tmp")
        sites.to_parquet(tmp, write_covering_bbox=True)
        table = pq.read_table(tmp)
        fields = []
        for f in table.schema:
            metadata = dict(f.metadata or {})
            if f.name in units:
                metadata[b"unit"] = units[f.name].encode()
            fields.append(pa.field(f.name, f.type, metadata=metadata))
        schema = pa.schema(fields, metadata={**(table.schema.metadata or {}), **footer})
        pq.write_table(table.cast(schema), tmp)
        os.replace(tmp, path)
    elif suffix == ".gpkg":
        if geometry is None or geometry.name not in sites.columns:
            raise ConfigError(
                f"{path} is a GeoPackage, which holds geometries: the table has none to write",
                code="E101",
            )
        tmp = path.with_suffix(".tmp.gpkg")
        layer_metadata = {k.decode(): v.decode() for k, v in footer.items()}
        layer_metadata["hmp.units"] = json.dumps(units)
        sites.to_file(tmp, driver="GPKG", layer=SITE, metadata=layer_metadata)
        os.replace(tmp, path)
    else:
        raise ConfigError(
            f"{path} is a {suffix or 'suffixless'} file, a sites table writes .parquet or .gpkg",
            code="E101",
        )
    return path


# -- what one row sets in a project -----------------------------------------------------------


def _empty(cell: Any) -> bool:
    """Whether a cell sets nothing: None, NaN, NA or a blank text."""
    if cell is None:
        return True
    if isinstance(cell, str):
        return not cell.strip()
    if isinstance(cell, list | tuple | dict):
        return False
    try:
        import pandas as pd

        return bool(pd.isna(cell))
    except (TypeError, ValueError):
        return False


def _outlet_of(cell: Any) -> tuple[float, float]:
    """An outlet cell as [x, y] in m: a point, a pair, or a text "x, y"."""
    if hasattr(cell, "x") and hasattr(cell, "y"):
        return (float(cell.x), float(cell.y))
    if isinstance(cell, list | tuple) and len(cell) == 2:
        return (float(cell[0]), float(cell[1]))
    text = str(cell).strip().strip("[]()")
    parts = [p for p in text.replace(",", " ").split() if p]
    if len(parts) == 2:
        return (float(parts[0]), float(parts[1]))
    raise ConfigError(f"the outlet cell {cell!r} is not a point, write [x, y] in m", code="E101")


def _polygon_path(cell: Any, site: str, folder: Path | None) -> Path:
    """A polygon cell as the path of its file, written under `folder` when it is not one yet."""
    if isinstance(cell, Path | str) and not hasattr(cell, "geom_type"):
        return Path(cell)
    if folder is None:
        raise ConfigError(
            f"the polygon of site {site!r} needs folder= so it is written as a file, "
            "site.polygon reads a path",
            code="E101",
        )
    import geopandas as gpd

    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{site}.gpkg"
    if target.is_file():
        try:
            if gpd.read_file(target).geometry.iloc[0].equals(cell):
                return target
        except (ValueError, IndexError, RuntimeError):
            pass
    gpd.GeoDataFrame(geometry=[cell], crs=None).to_file(target, driver="GPKG", layer="polygon")
    return target


def values_of(
    row: Mapping[str, Any], *, bind: Mapping[str, str] | None = None, folder: Path | None = None
) -> dict[str, Any]:
    """What one row of a sites table sets in a project file, as `{dotted key: value}`.

    A column known by its name binds alone: `site` -> `site.name`, `gauge` ->
    `site.gauge`, `outlet` (or the `x_outlet`/`y_outlet` pair, or a point geometry) ->
    `site.outlet`, a polygon (a polygon geometry or a `polygon` column) ->
    `site.polygon`. A column named like a dotted key of the project file sets this key
    (`data.recharge.factor`, `model.K`); a dotted column the schema does not know is
    refused with the nearest key. `bind` renames an existing column to a key. An empty
    cell sets nothing. The other columns are covariates and are not returned.

    `folder` is where the polygon of the row is written when the cell is a geometry.
    """
    from hydromodpy.config.explain import explain
    from hydromodpy.config.schema import project_class

    out: dict[str, Any] = {}
    for column, cell in row.items():
        if _empty(cell):
            continue
        if column in ("x_outlet", "y_outlet"):
            continue  # the pair is read as one outlet, after the loop
        key = (bind or {}).get(str(column))
        if key is None:
            if column == SITE:
                key = "site.name"
            elif column == "gauge":
                key = "site.gauge"
            elif hasattr(cell, "geom_type") and cell.geom_type == "Point":
                key = "site.outlet"  # the geometry of an outlet layer
            elif hasattr(cell, "geom_type"):
                key = "site.polygon"  # the geometry of a delineated catchment
            elif column in OUTLET_COLUMNS or column == "polygon":
                key = "site.outlet" if column in OUTLET_COLUMNS else "site.polygon"
            elif "." in str(column):
                key = str(column)
            else:
                continue
        if "." in key:
            keys = tuple(key.split("."))
            if field_at(project_class(), keys) is None:
                try:
                    explain(key)
                except NotFoundError as error:
                    raise ConfigError(
                        f"the column {column!r} sets no key of a project file: {error.message}",
                        code="E101",
                    ) from None
        if key == "site.outlet":
            out[key] = list(_outlet_of(cell))
        elif key == "site.polygon":
            out[key] = str(_polygon_path(cell, str(row.get(SITE, "site")), folder))
        elif key == "site.name":
            out[key] = str(cell)
        else:
            out[key] = cell
    if "site.outlet" not in out and all(c in row for c in ("x_outlet", "y_outlet")):
        if not _empty(row["x_outlet"]) and not _empty(row["y_outlet"]):
            out["site.outlet"] = [float(row["x_outlet"]), float(row["y_outlet"])]
    return out


def with_calibrated(sites, results):
    """The calibrated parameters of a result table as columns of the next sites table.

    `results` is the table a former campaign wrote, or a table of calibration sessions:
    it holds a `site` column and one column per parameter. A column that is a dotted key
    of a project file (`model.K`) is copied as it is; a bare column that is a key of
    `[model]` (`K`) is copied as `model.K`, so `values_of` binds it on the next run.
    """
    from hydromodpy.config.schema import project_class

    sites = sites if hasattr(sites, "columns") else read(sites)
    results = results if hasattr(results, "columns") else read_results(results)
    if SITE not in results.columns:
        raise ConfigError(
            f"the results table needs a {SITE!r} column to join on, it has "
            f"{', '.join(map(str, results.columns))}",
            code="E101",
        )
    if all(name in results.columns for name in CAMPAIGN_COLUMNS):
        results = _with_si_units(results)
    out = sites.copy()
    model_keys = set(project_class().model_fields["model"].annotation.model_fields)
    for column in results.columns:
        if column == SITE:
            continue
        target = (
            column
            if "." in str(column)
            else f"model.{column}"
            if str(column) in model_keys
            else None
        )
        if target is None:
            continue
        if field_at(project_class(), tuple(target.split("."))) is None:
            continue
        mapping = dict(zip(results[SITE].astype(str), results[column], strict=True))
        out[target] = [mapping.get(str(s)) for s in out[SITE]]
    return out


# -- the design of the parameters --------------------------------------------------------------


def _si_bound(value: Any) -> float:
    """A bound of a design parameter in SI: a bare number is SI, a text carries its unit."""
    from hydromodpy.units import kind_of, parse, to_si

    try:
        if isinstance(value, str):
            number, unit = parse(value)
            return float(to_si(number, unit, kind_of(unit)) if unit else number)
        return float(value)
    except (TypeError, ValueError) as error:
        raise ConfigError(f"[sites.design] bounds: {error}", code="E101") from None


def points_of(design: DesignOptions) -> list[dict[str, Any]]:
    """The `n` points of a `[sites.design]`, drawn by scipy.stats.qmc with its `seed`.

    Each point maps a dotted key of the project file to a value in SI, interpolated in
    its bounds, in log when the parameter asks for it.
    """
    import numpy as np
    from scipy.stats import qmc

    keys = list(design.parameters)
    if not keys:
        raise ConfigError(
            "[sites.design] parameters is empty, name the keys to sample", code="E101"
        )
    low = np.array([_si_bound(design.parameters[k].bounds[0]) for k in keys])
    high = np.array([_si_bound(design.parameters[k].bounds[1]) for k in keys])
    if not (low < high).all():
        bad = keys[int(np.argmin(high - low))]
        raise ConfigError(
            f"[sites.design.parameters.{bad}] bounds are not increasing, write [low, high]",
            code="E101",
        )
    flat = [k for k, lo in zip(keys, low, strict=True) if design.parameters[k].log and lo <= 0]
    if flat:
        raise ConfigError(
            f"[sites.design.parameters.{flat[0]}] log needs a low bound above zero", code="E101"
        )
    engines = {
        "lhs": lambda d, seed: qmc.LatinHypercube(d=d, seed=seed),
        "sobol": lambda d, seed: qmc.Sobol(d=d, scramble=True, seed=seed),
        "halton": lambda d, seed: qmc.Halton(d=d, scramble=True, seed=seed),
        "random": lambda d, seed: qmc.RandomEngine(d=d, seed=seed),
    }
    unit = engines[design.method](len(keys), design.seed).random(design.n)
    points = []
    for row in unit:
        point = {}
        for key, spec, lo, hi, u in zip(
            keys, design.parameters.values(), low, high, row, strict=True
        ):
            point[key] = float(lo * (hi / lo) ** u) if spec.log else float(lo + u * (hi - lo))
        points.append(point)
    return points
