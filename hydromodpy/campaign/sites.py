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

`from_hubeau` makes the table from the gauges of a rectangle, and `[sites.hubeau]` calls it when the
file of the table is not there yet.

Coordinates are metres in a projected CRS (or degrees for `longitude`/`latitude`);
areas are m2. A polygon cell is written to `<folder>/<site>.gpkg` when `values_of`
gives a `folder`, because `site.polygon` reads a file.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from hydromodpy.call import Call, require_path
from hydromodpy.config.sites import DesignOptions, HubeauOptions
from hydromodpy.errors import ConfigError, DataError, NotFoundError
from hydromodpy.events import detail, doing, note
from hydromodpy.io import atomic_write_text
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

MISSING_COLUMN = "missing"
"""The kinds of data a run lacks, a column of results written only when a run lacks one."""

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

    Parameters
    ----------
    frame : pandas.DataFrame | geopandas.GeoDataFrame
        Table as read or as made in a script. From `campaign.sites._opened` or set in
        `campaign.sites.table`.
    crs : str | None
        CRS of the coordinates, None to keep the one of the table or of the project.
    project_crs : str | None
        CRS of the project, used for coordinate columns without a CRS.

    Returns
    -------
    geopandas.GeoDataFrame | pandas.DataFrame
        GeoDataFrame with its points, or a DataFrame for a table without coordinates.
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

    Parameters
    ----------
    path : Path | str
        CSV, GeoPackage or GeoParquet file of the sites.
    crs : str | None, optional
        CRS of the coordinates, which replaces the one of the file.
    project_crs : str | None, optional
        CRS of the project, see `campaign.sites.table`.

    Returns
    -------
    geopandas.GeoDataFrame | pandas.DataFrame
        Checked sites table.
    """
    return table(_opened(path), crs=crs, project_crs=project_crs)


def read_results(path: Path | str):
    """The result table a campaign wrote, one row per case, so a site may be on several rows.

    Parameters
    ----------
    path : Path | str
        Result table of a campaign. Set in `api.verbs.subject_named` or
        `campaign.sites.with_calibrated`.

    Returns
    -------
    geopandas.GeoDataFrame | pandas.DataFrame
        The table, without the checks of a sites table.
    """
    return _as_geo(_opened(path), None, None)


def _opened(path: Path | str):
    """The table of a file, as it is written.

    Parameters
    ----------
    path : Path | str
        File of a table, `~` allowed.

    Returns
    -------
    pandas.DataFrame | geopandas.GeoDataFrame
        The table of the file.

    Raises
    ------
    ConfigError
        When the extension is not read or the file does not exist.
    """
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

    Parameters
    ----------
    frame : pandas.DataFrame | geopandas.GeoDataFrame
        Table with a `site` column.
    crs : str | None, optional
        CRS of the coordinates.
    project_crs : str | None, optional
        CRS a project reads its outlet in.

    Returns
    -------
    geopandas.GeoDataFrame | pandas.DataFrame
        Checked sites table, projected to `project_crs` when it carries coordinates.

    Raises
    ------
    ConfigError
        When the site names, the reserved columns or the CRS are wrong.
    """
    import geopandas as gpd

    frame = _as_geo(frame, crs, project_crs)
    if SITE not in frame.columns:
        raise ConfigError(
            f"the sites table needs a {SITE!r} column, it has {', '.join(map(str, frame.columns))}",
            code="E101",
        )
    reserved = [name for name in (*CAMPAIGN_COLUMNS, MISSING_COLUMN) if name in frame.columns]
    if set(CAMPAIGN_COLUMNS) <= set(reserved):
        frame = _with_si_units(frame).drop(columns=reserved)
    elif reserved:
        raise ConfigError(
            f"the sites table has a column {reserved[0]!r}, which the campaign writes over: rename "
            f"it, the reserved names are {', '.join((*CAMPAIGN_COLUMNS, MISSING_COLUMN))}",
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

    Parameters
    ----------
    results : pandas.DataFrame
        Result table of a campaign, parameters in SI. Set in `campaign.sites.table` or
        `campaign.sites.with_calibrated`.

    Returns
    -------
    pandas.DataFrame
        Copy whose parameter cells are texts with their unit.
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

    Parameters
    ----------
    sites : geopandas.GeoDataFrame | pandas.DataFrame
        Table to write. From `campaign.run.frame_of`.
    path : Path | str
        Output file, `.parquet` or `.gpkg`. Set in `campaign.run.written`.
    study : Study or None, optional
        Fields of the [study] section for the metadata. From `Campaign.study`.

    Returns
    -------
    Path
        The path written.

    Raises
    ------
    ConfigError
        When the extension is not written, or a GeoPackage has no geometry.
    """
    import json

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
        tmp.replace(path)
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
        tmp.replace(path)
    else:
        raise ConfigError(
            f"{path} is a {suffix or 'suffixless'} file, a sites table writes .parquet or .gpkg",
            code="E101",
        )
    return path


# -- the gauges of Hub'Eau --------------------------------------------------------------------


def from_hubeau(
    options: HubeauOptions | Mapping[str, Any], *, crs: str | None = None, call: Call | None = None
):
    """Make a sites table from the discharge gauges of a rectangle, one site per gauged place.

        sites = hmp.sites.from_hubeau({"bbox": [...], "min_years": 15}, crs="EPSG:2154")

    A place may hold several stations, one after the other: the one open for the longest is its
    gauge. The outlet is where the service puts the station. The cut of the catchment moves it onto
    the river of the DEM (`site.snap_window`) and warns when the area is not the published one.

    Parameters
    ----------
    options : HubeauOptions | Mapping[str, Any]
        Rectangle, years and areas asked, as in `[sites.hubeau]`.
    crs : str | None, optional
        CRS of the points of the table, and of the rectangle when `options` gives none. None for the
        one of `options`.
    call : Call | None, optional
        Bounds of the requests, None for a local call.

    Returns
    -------
    geopandas.GeoDataFrame
        Sites table with the columns `site` (code of the place), `gauge`, `name`, `opened`,
        `closed`, `years` and `gauge_area_km2`. `attrs["left_out"]` gives the reason of each
        station left out, by its code.

    Raises
    ------
    ConfigError
        When the rectangle has no CRS.
    DataError
        When no gauge is kept.
    """
    import geopandas as gpd
    import pandas as pd
    from pyproj import Transformer

    from hydromodpy.data.stations import gauges_in

    options = HubeauOptions.model_validate(options)
    written_in = options.crs or crs
    if written_in is None:
        raise ConfigError("the bbox of [sites.hubeau] needs a crs, or [site] crs", code="E102")
    degrees = Transformer.from_crs(written_in, "EPSG:4326", always_xy=True)
    found = gauges_in(call or Call.local(), degrees.transform_bounds(*options.bbox))

    first = found["opened"].clip(lower=pd.Timestamp(options.start) if options.start else None)
    last = found["closed"].fillna(pd.Timestamp.today().normalize())
    last = last.clip(upper=pd.Timestamp(options.end) if options.end else None)
    found["years"] = ((last - first).dt.days / 365.25).clip(lower=0.0).round(1)

    left_out: dict[str, str] = {}

    def leave(which, reason) -> None:
        """Write the reason of the stations of a mask, unless they have one.

        Parameters
        ----------
        which : pandas.Series
            True for the stations left out.
        reason : Callable
            Function of the row of a station that gives the reason.
        """
        for _, row in found[which].iterrows():
            left_out.setdefault(row["gauge"], reason(row))

    leave(found["longitude"].isna(), lambda row: "it has no coordinates")
    if options.min_years is not None:
        leave(found["years"].isna(), lambda row: "its opening day is not published")
        leave(found["years"] < options.min_years, lambda row: f"it was open {row['years']:g} years")
    if options.smallest_area is not None or options.largest_area is not None:
        area = found["area_km2"]
        low, high = (options.smallest_area or 0.0) / 1e6, (options.largest_area or math.inf) / 1e6
        leave(area.isna(), lambda row: "its area is not published")
        leave((area < low) | (area > high), lambda row: f"it drains {row['area_km2']:g} km2")
    kept = found[~found["gauge"].isin(list(left_out))]
    kept = kept.sort_values(["site", "years", "gauge"], ascending=[True, False, True])
    second = kept["site"].duplicated()
    left_out |= dict.fromkeys(kept["gauge"][second], "another station of its site was open longer")
    kept = kept[~second].reset_index(drop=True)
    if kept.empty:
        said = "; ".join(f"{gauge}, {why}" for gauge, why in list(left_out.items())[:5])
        raise DataError(
            f"no gauge of Hub'Eau is kept in the rectangle {list(options.bbox)} of {written_in}, "
            f"{len(left_out)} are left out" + (f": {said}" if said else ""),
            code="E207",
        )
    points = gpd.points_from_xy(kept["longitude"], kept["latitude"], crs="EPSG:4326")
    out = gpd.GeoDataFrame(
        kept.rename(columns={"area_km2": "gauge_area_km2"}).drop(columns=["longitude", "latitude"]),
        geometry=points,
    )
    order = ["site", "gauge", "name", "opened", "closed", "years", "gauge_area_km2", "geometry"]
    out = table(out[order], project_crs=crs or options.crs)
    out.attrs["left_out"] = left_out
    return out


def make_table(project, call: Call) -> None:
    """Write the file of the table that `[sites.hubeau]` asks, unless it is there.

    A CSV holds the outlets in degrees, in the columns `longitude` and `latitude`, so it says by
    itself where they are.

    Parameters
    ----------
    project : ProjectBase
        Project with [sites].
    call : Call
        Bounds of the requests and of the file.
    """
    options, path = project.sites, project.root / project.sites.table
    if options.hubeau is None or path.exists():
        return
    require_path(call.bounds, path, "[sites] table")
    if path.suffix.lower() not in (".csv", ".gpkg", ".parquet"):
        raise ConfigError(
            f"[sites.hubeau] writes a .csv, a .gpkg or a .parquet, table is {options.table}",
            code="E101",
        )
    with doing(call, "sites"):
        sites = from_hubeau(options.hubeau, crs=project.site.crs, call=call)
        left_out = sites.attrs.pop("left_out")
        for gauge, why in left_out.items():
            detail(f"{gauge} is left out: {why}")
        if path.suffix.lower() == ".csv":
            degrees = sites.geometry.to_crs("EPSG:4326")
            flat = sites.drop(columns="geometry").assign(
                longitude=degrees.x.round(7), latitude=degrees.y.round(7)
            )
            atomic_write_text(path, flat.to_csv(index=False, date_format="%Y-%m-%d"))
        else:
            write(sites, path)
        note(f"{len(sites)} gauges written in {options.table}, {len(left_out)} left out")


# -- what one row sets in a project -----------------------------------------------------------


def _empty(cell: Any) -> bool:
    """Whether a cell sets nothing: None, NaN, NA or a blank text.

    Parameters
    ----------
    cell : Any
        Cell of a sites table.

    Returns
    -------
    bool
        True when the cell sets nothing.
    """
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
    """An outlet cell as [x, y] in m: a point, a pair, or a text "x, y".

    Parameters
    ----------
    cell : Any
        Point, pair or text "x, y". Set in `campaign.sites.values_of`.

    Returns
    -------
    x : float
        Outlet x, in m.
    y : float
        Outlet y, in m.

    Raises
    ------
    ConfigError
        When the cell is not a point.
    """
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
    """A polygon cell as the path of its file, written under `folder` when it is not one yet.

    Parameters
    ----------
    cell : Any
        Polygon or path of its file. Set in `campaign.sites.values_of`.
    site : str
        Name of the site, which names the file. Set in `campaign.sites.values_of`.
    folder : Path | None
        Folder where a geometry is written, None when no folder is given. Set in
        `campaign.calibrate.site_projects` or `campaign.run._jobs_of`.

    Returns
    -------
    Path
        Path of the polygon file.

    Raises
    ------
    ConfigError
        When a geometry has no folder to be written in.
    """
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

    Parameters
    ----------
    row : Mapping[str, Any]
        Row of a sites table. Set in `campaign.calibrate.site_projects` or `campaign.run._jobs_of`.
    bind : Mapping[str, str] | None, optional
        Column names mapped to dotted keys, from `[sites.bind]`.
    folder : Path | None, optional
        Folder where the polygon of the row is written. Set in `campaign.calibrate.site_projects` or
        `campaign.run._jobs_of`.

    Returns
    -------
    dict[str, Any]
        Values by dotted key.

    Raises
    ------
    ConfigError
        When a column sets no key of a project file, or an outlet or a polygon cell cannot be used.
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

    Parameters
    ----------
    sites : DataFrame | str | Path
        Next sites table or its file.
    results : DataFrame | str | Path
        Result table of a campaign or of calibration sessions, or its file.

    Returns
    -------
    geopandas.GeoDataFrame | pandas.DataFrame
        Copy of the sites with one column per calibrated parameter.

    Raises
    ------
    ConfigError
        When the results have no `site` column.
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
    """A bound of a design parameter in SI: a bare number is SI, a text carries its unit.

    Parameters
    ----------
    value : Any
        Bare number in SI, or text with its unit. From `DesignOptions.parameters`.

    Returns
    -------
    float
        Value in SI.

    Raises
    ------
    ConfigError
        When the text or its unit cannot be read.
    """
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

    Parameters
    ----------
    design : DesignOptions
        The `[sites.design]` section of the project. From `SitesOptions.design`.

    Returns
    -------
    list[dict[str, Any]]
        One mapping of dotted keys to SI values per point.

    Raises
    ------
    ConfigError
        When there is no parameter, or bounds are not increasing or not positive for a log.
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
