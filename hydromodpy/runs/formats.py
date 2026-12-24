"""The file formats an export writes: one writer per format, gathered in `FORMATS`.

    FORMATS["geotiff"].function(ctx)   # writes the files of one request

A writer takes a `WriteContext` and returns the files it wrote. It gets what the request
reduced to (`Reduced`), one per variable: several only for a format that holds them
`together` in one file. `export.check` refuses a request a format does not hold before
anything is written. The registry is opened to the entry points of the group
`export.format` by the `__init__.py` of `runs/`: a plugin declares its `Format`.

A CSV has `.` as decimal mark whatever the locale, ISO times, UTF-8. A vector file
carries the CRS of the run, or the one asked. A raster writes `nodata` where no value is,
because a GIS would read NaN as a value.
"""

from __future__ import annotations

import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from hydromodpy.errors import ConfigError, StoreError
from hydromodpy.fields import FIELDS, cf_attributes
from hydromodpy.grid import Grid, locate
from hydromodpy.io import sha256_file
from hydromodpy.runs.privacy import without_secrets
from hydromodpy.runs.run import Run

SHAPEFILE_NAME = 10
"""A Shapefile column name holds at most ten characters."""

TIME_ATTRS = {
    "units": "seconds since 1970-01-01T00:00:00Z",
    "calendar": "proleptic_gregorian",
    "standard_name": "time",
    "axis": "T",
    "long_name": "Time at the end of each exported interval",
}
"""CF attributes of the time axis of an exported NetCDF."""

TOPOLOGY = (
    "mesh",
    "node_x",
    "node_y",
    "face_x",
    "face_y",
    "face_node_connectivity",
    "edge_node_connectivity",
    "edge_face_connectivity",
    "crs",
    "face",
    "layer",
)
"""The UGRID arrays an exported NetCDF carries beside its fields."""


@dataclass(frozen=True)
class Reduced:
    """What one variable of a request reduces to before a format writes it.

    Parameters
    ----------
    kind : str
        One of "field", "series", "table", "layer", "raster", "mesh" or "run".
    variable : str
        Current name of the variable, after the conversions.
    data : Any, optional
        DataArray (time, [layer], face) for a field, DataFrame for a series or a table, GeoDataFrame
        for a layer, dict (values, transform, crs) for a raster.
    units : str, optional
        Unit of the values.
    statistic : str, optional
        Statistic that groups the values.
    space : str, optional
        "cells", "catchment", "points", "stations" or the zone file.
    times : np.ndarray | None, optional
        End of each output step, datetime64[s].
    labels : tuple[str, ...], optional
        One per output step, for file and column names.
    one_instant : bool, optional
        True when each output step is one period, not a group.
    static : bool, optional
        True when the field does not vary in time.
    geometry : Any, optional
        Zones as a GeoDataFrame.
    name : str, optional
        Stem of the automatic file name.
    """

    kind: str  # "field", "series", "table", "layer", "raster", "mesh" or "run"
    variable: str  # the name of today, after the conversions
    data: Any = None
    units: str = ""
    statistic: str = "mean"
    space: str = "cells"  # "cells", "catchment", "points", "stations" or the zone file
    times: np.ndarray | None = None  # datetime64[s], the end of each output step
    labels: tuple[str, ...] = ("",)  # one per output step, for file and column names
    one_instant: bool = False  # each output step is one period, not a group
    static: bool = False  # the field does not vary in time
    geometry: Any = None  # the zones as a GeoDataFrame
    name: str = ""  # stem of the automatic file name


@dataclass(frozen=True)
class WriteContext:
    """What a writer needs: the run, its mesh, the reduced variables, where and how.

    Parameters
    ----------
    run : Run
        Run that is exported.
    grid : Grid
        Mesh of the run.
    parts : tuple[Reduced, ...]
        Reduced variables to write, several only for a format that holds them together.
    folder : Path
        Resolved output folder, which exists.
    file : Path | None
        Exact file of the request, None when it names none.
    format : Format
        Format that writes the files.
    crs : str | None
        CRS asked for the output, None when the request names none, from `[[export]]`.
    resolution : float | None
        Pixel size of a GeoTIFF, in m, None for the side of the smallest cell, from `[[export]]`.
    nodata : float
        Value of a GeoTIFF pixel without data, from `[[export]]`.
    max_pixels : int, optional
        Largest GeoTIFF written, in pixels, from `[[export]]`.
    """

    run: Run
    grid: Grid
    parts: tuple[Reduced, ...]
    folder: Path  # the resolved output folder, it exists
    file: Path | None  # the exact file of the request, when `file` names one
    format: Format
    crs: str | None
    resolution: float | None
    nodata: float
    max_pixels: int = 100_000_000

    @property
    def reduced(self) -> Reduced:
        """The first variable, the only one of a format that does not hold several."""
        return self.parts[0]


@dataclass(frozen=True)
class Format:
    """One export format: what it holds, and the one function that writes it.

    Parameters
    ----------
    suffix : str
        File suffix with its dot, such as ".nc".
    writes : tuple[str, ...]
        Kinds of variable the format holds.
    instants : str
        "one" for one file per instant, "many" for every instant in one file.
    reprojects : tuple[str, ...]
        Kinds that `crs` reprojects.
    together : bool
        Whether one file holds several variables.
    function : Callable[[WriteContext], list[Path]]
        Writer of the format, which returns the files it wrote.
    help : str
        Description of the format in words.
    """

    suffix: str  # ".nc"
    writes: tuple[str, ...]  # the kinds it holds
    instants: str  # "one": one file per instant, "many": every instant in one file
    reprojects: tuple[str, ...]  # the kinds `crs` reprojects
    together: bool  # whether one file holds several variables
    function: Callable[[WriteContext], list[Path]]
    help: str


def _crs_of(grid: Grid) -> str | None:
    """The CRS of the mesh as text, `EPSG:2154` (the store keeps the epsg code as an int).

    Parameters
    ----------
    grid : Grid
        Mesh of the run. From `WriteContext.grid`.

    Returns
    -------
    str | None
        CRS as text such as `EPSG:2154`, None when the mesh has none.
    """
    crs = grid.crs
    if crs is None:
        return None
    return f"EPSG:{crs}" if isinstance(crs, int) else str(crs)


def path_of(ctx: WriteContext, label: str = "") -> Path:
    """Give the path of the file a writer writes.

    It is `file` when the request names one, else `<variable>[_<instant>]` under the folder. The
    instant is in the name only for a format of one instant per file. A plugin format of the annex
    reads it too.

    Parameters
    ----------
    ctx : WriteContext
        Request being written.
    label : str, optional
        Label of the instant. Its colons are removed, since Windows takes none in a file name. Set
        in `runs.formats.write_geotiff` or `runs.formats.write_vtu`.

    Returns
    -------
    Path
        Path of the file.

    Raises
    ------
    ConfigError
        When `file` names one file and the request holds several instants.
    """
    one = ctx.format.instants == "one"
    if ctx.file is not None:
        if one and len(ctx.reduced.labels) > 1:
            raise ConfigError(
                f"file {ctx.file.name} names one file, but the request holds "
                f"{len(ctx.reduced.labels)} instants: use folder for several files",
                code="E101",
            )
        return ctx.file
    label = label.replace(":", "")  # Windows takes no colon in a file name
    tail = f"_{label}" if one and label else ""
    return ctx.folder / f"{ctx.reduced.name or ctx.reduced.variable}{tail}{ctx.format.suffix}"


def _cell_methods(reduced: Reduced) -> str:
    """The `cell_methods` of an exported field: what was done over time and over area.

    An output step that is one period of the run is a `point` in time; a grouped one
    carries the statistic that reduced it. Over area, the field keeps its own method:
    `sum` for an extensive field, `mean` for an intensive one.

    Parameters
    ----------
    reduced : Reduced
        Variable of an exported field. Set in `runs.formats.write_netcdf`.

    Returns
    -------
    str
        CF `cell_methods` text, over time and over area.
    """
    spec = FIELDS.get(reduced.variable)
    area = "mean"
    if spec is not None:
        tokens = spec.cell_methods.split()
        if "area:" in tokens:
            area = tokens[tokens.index("area:") + 1]
    time_method = "point" if reduced.one_instant else reduced.statistic
    return f"time: {time_method} area: {area}"


# -- NetCDF (UGRID, CF) -----------------------------------------------------------------------


def write_netcdf(ctx: WriteContext) -> list[Path]:
    """Write the mesh topology and the fields as one NetCDF file.

    The file follows UGRID-1.0 and CF-1.11 and is readable by QGIS and by `xugrid.open_dataset`.

    Parameters
    ----------
    ctx : WriteContext
        Request with one or several fields.

    Returns
    -------
    list[Path]
        The file written, in a list of one.
    """
    src = ctx.run.dataset()
    ds = src[[v for v in TOPOLOGY if v in src.variables]].copy()
    ds.attrs = dict(src.attrs)
    for reduced in ctx.parts:
        array = reduced.data
        if reduced.static:
            # a time of its own would be aligned on the time of the other fields
            array = array.isel(time=0, drop=True)
        else:
            # epoch seconds with CF units in the attributes: xarray writes them as they are
            array = array.assign_coords(time=("time", reduced.times.astype("int64")))
        spec = FIELDS.get(reduced.variable)
        attrs = dict(cf_attributes(reduced.variable)) if spec else {}
        attrs |= {
            "long_name": spec.long_name if spec else reduced.variable,
            "units": reduced.units,
            "cell_methods": _cell_methods(reduced),
            "statistic": reduced.statistic,
            "space": reduced.space,
        }
        ds[reduced.variable] = array
        ds[reduced.variable].attrs = {k: v for k, v in attrs.items() if v not in (None, "")}
    if "time" in ds.coords:
        ds["time"].attrs = dict(TIME_ATTRS)
        ds["time"].encoding = {}
    out = path_of(ctx)
    ds.to_netcdf(out, engine="netcdf4")
    return [out]


# -- GeoTIFF ------------------------------------------------------------------------------------


def write_geotiff(ctx: WriteContext) -> list[Path]:
    """Write a terrain raster or a mesh field as GeoTIFF.

    A terrain raster keeps its own pixels. A mesh field is rasterised at `resolution` (default: the
    side of the smallest cell), one file per instant, each pixel taking the cell that holds its
    centre.

    Parameters
    ----------
    ctx : WriteContext
        Request with a raster or a field.

    Returns
    -------
    list[Path]
        Files written.

    Raises
    ------
    ConfigError
        When the raster exceeds `max_pixels`, or `file` names one file for several instants.
    """
    from rasterio.transform import Affine, from_origin

    reduced = ctx.reduced
    if reduced.kind == "raster":
        values = reduced.data["values"]
        band = np.where(np.isfinite(values), values, ctx.nodata).astype("float32")
        transform = Affine(*reduced.data["transform"])
        out = path_of(ctx)
        _write_raster(out, band, transform, reduced.data["crs"] or None, ctx.crs, ctx.nodata)
        return [out]
    values = np.asarray(reduced.data.values, dtype=float)  # (t, face)
    grid = ctx.grid
    resolution = ctx.resolution or float(np.sqrt(np.min(grid.area)))
    xy = np.asarray(grid.vertices, dtype=float)[:, :2]
    (xmin, ymin), (xmax, ymax) = xy.min(axis=0), xy.max(axis=0)
    # a rounding of the last digit is not one more pixel
    width = int(np.ceil((xmax - xmin) / resolution - 1e-6))
    height = int(np.ceil((ymax - ymin) / resolution - 1e-6))
    if width * height > ctx.max_pixels:
        raise ConfigError(
            f"a raster of {width * height:,} pixels at {resolution:g} m is above the "
            f"{ctx.max_pixels:,} allowed: give a coarser resolution or raise max_pixels",
            code="E101",
        )
    px = xmin + (np.arange(width) + 0.5) * resolution
    py = ymax - (np.arange(height) + 0.5) * resolution
    cell = locate(grid, np.column_stack([np.tile(px, height), np.repeat(py, width)]))
    transform = from_origin(xmin, ymax, resolution, resolution)
    paths = []
    for label, column in zip(reduced.labels, values, strict=True):
        band = np.where(cell >= 0, column[np.clip(cell, 0, None)], np.nan)
        band = np.where(np.isfinite(band), band, ctx.nodata).astype("float32")
        out = path_of(ctx, label)
        _write_raster(
            out, band.reshape(height, width), transform, _crs_of(grid), ctx.crs, ctx.nodata
        )
        paths.append(out)
    return paths


def _write_raster(out: Path, band, transform, src_crs, dst_crs, nodata: float) -> None:
    """Write one band as a GeoTIFF, reprojected (nearest) when `dst_crs` differs.

    Parameters
    ----------
    out : Path
        GeoTIFF to write. Set in `runs.formats.write_geotiff`.
    band : np.ndarray
        Pixel values (rows, columns), float32. Set in `runs.formats.write_geotiff`.
    transform : Affine
        Affine transform of the band. Set in `runs.formats.write_geotiff`.
    src_crs : str | None
        CRS of the band, None when it has none. From `runs.formats._crs_of` or set in
        `runs.formats.write_geotiff`.
    dst_crs : str | None
        CRS asked for the file, None to keep `src_crs`. From `WriteContext.crs`.
    nodata : float
        Value of a pixel without data. From `WriteContext.nodata`.
    """
    import rasterio
    from rasterio.transform import array_bounds
    from rasterio.warp import Resampling, calculate_default_transform, reproject

    if dst_crs is not None and dst_crs != src_crs:
        rows, cols = band.shape
        warped_transform, width, height = calculate_default_transform(
            src_crs, dst_crs, cols, rows, *array_bounds(rows, cols, transform)
        )
        warped = np.full((height, width), nodata, dtype="float32")
        reproject(
            band,
            warped,
            src_transform=transform,
            src_crs=src_crs,
            dst_transform=warped_transform,
            dst_crs=dst_crs,
            src_nodata=nodata,
            dst_nodata=nodata,
            resampling=Resampling.nearest,
        )
        band, transform, src_crs = warped, warped_transform, dst_crs
    with rasterio.open(
        out,
        "w",
        driver="GTiff",
        height=band.shape[0],
        width=band.shape[1],
        count=1,
        dtype="float32",
        crs=src_crs,
        transform=transform,
        nodata=nodata,
    ) as dst:
        dst.write(band, 1)


# -- CSV and Parquet -----------------------------------------------------------------------------


def _frame_of(ctx: WriteContext):
    """Build the table a CSV or a Parquet file writes.

    Dates are ISO text and a series gets what was done to it as columns. A layer stays a
    GeoDataFrame, written as GeoParquet.

    Parameters
    ----------
    ctx : WriteContext
        Request with a series, a table or a layer.

    Returns
    -------
    DataFrame | GeoDataFrame
        Copy of the data, a layer being reprojected to `crs` when asked.
    """
    import pandas as pd

    reduced = ctx.reduced
    frame = reduced.data.copy()
    if reduced.kind == "layer":
        return frame.to_crs(ctx.crs) if ctx.crs else frame
    for column in frame.columns:
        if pd.api.types.is_datetime64_any_dtype(frame[column]):
            frame[column] = frame[column].dt.strftime("%Y-%m-%d %H:%M:%S")
    if reduced.kind == "series":
        frame["statistic"] = reduced.statistic
        frame["units"] = reduced.units
        frame["space"] = reduced.space
    return frame


def write_csv(ctx: WriteContext) -> list[Path]:
    """Write the table as a CSV file.

    The separator is `,` and the decimal mark `.` whatever the locale, in UTF-8, with times as ISO
    text.

    Parameters
    ----------
    ctx : WriteContext
        Request with a series or a table.

    Returns
    -------
    list[Path]
        The file written, in a list of one.
    """
    frame = _frame_of(ctx)
    out = path_of(ctx)
    frame.to_csv(out, index=False, sep=",", decimal=".", lineterminator="\n", encoding="utf-8")
    return [out]


def write_parquet(ctx: WriteContext) -> list[Path]:
    """Write the table as a Parquet file.

    Parameters
    ----------
    ctx : WriteContext
        Request with a series, a table or a layer.

    Returns
    -------
    list[Path]
        The file written, in a list of one.
    """
    frame = _frame_of(ctx)
    out = path_of(ctx)
    frame.to_parquet(out, index=False)
    return [out]


# -- GeoPackage and Shapefile ---------------------------------------------------------------------


def _vector_frame(ctx: WriteContext, reduced: Reduced):
    """Build the GeoDataFrame a vector format writes.

    It holds a layer as it is, or the cells as polygons or the zones of the request with one column
    per instant.

    Parameters
    ----------
    ctx : WriteContext
        Request being written.
    reduced : Reduced
        Variable to turn into a table. From `WriteContext.reduced` or set in
        `runs.formats.write_geopackage`.

    Returns
    -------
    GeoDataFrame
        Geometries and values, in the CRS asked, else in that of the data.

    Raises
    ------
    ConfigError
        When the run and the request give no CRS, or a series has no polygons.
    """
    import geopandas as gpd

    from hydromodpy.grid import cell_polygons

    if reduced.kind == "layer":
        return reduced.data.to_crs(ctx.crs) if ctx.crs else reduced.data
    crs = _crs_of(ctx.grid)
    if crs is None and ctx.crs is None:
        raise ConfigError(
            'a vector file carries a CRS and the run has none: set crs = "EPSG:..."',
            code="E101",
        )
    if reduced.kind == "field":
        data = {
            label or "value": column
            for label, column in zip(reduced.labels, reduced.data.values, strict=True)
        }
        polygons = cell_polygons(ctx.grid.vertices, ctx.grid.cells)
        frame = gpd.GeoDataFrame(data, geometry=polygons, crs=crs)
    elif reduced.geometry is None:
        raise ConfigError(
            "a station series has no polygons to write as a vector file: use csv or "
            "parquet, or a file of zones with space",
            code="E101",
        )
    else:
        frame = reduced.geometry.copy()
        zone_column = next(c for c in frame.columns if c != "geometry")
        pivot = reduced.data.pivot(index="zone_id", columns="time", values=reduced.variable)
        for label in reduced.labels:
            frame[label] = frame[zone_column].map(pivot[label])
    if ctx.crs is not None and ctx.crs != crs:
        frame = frame.to_crs(ctx.crs)
    return frame


def _short_names(frame):
    """Column names of at most ten characters, unique, as a Shapefile requires.

    Parameters
    ----------
    frame : GeoDataFrame
        Table whose column names are too long for a Shapefile. From `runs.formats._vector_frame`.

    Returns
    -------
    GeoDataFrame
        Same table with unique names of at most ten characters.
    """
    used: set[str] = set()
    names = []
    for column in frame.columns:
        text = str(column)[:SHAPEFILE_NAME]
        rank = 1
        while text in used:
            rank += 1
            text = f"{str(column)[: SHAPEFILE_NAME - 1 - len(str(rank))]}_{rank}"
        used.add(text)
        names.append(text)
    return frame.set_axis(names, axis=1)


def write_geopackage(ctx: WriteContext) -> list[Path]:
    """Write one GeoPackage with one layer per variable, named after it.

    Parameters
    ----------
    ctx : WriteContext
        Request with one or several variables.

    Returns
    -------
    list[Path]
        The file written, in a list of one. An older file is replaced.
    """
    out = path_of(ctx)
    out.unlink(missing_ok=True)  # an older file would keep its other layers
    for reduced in ctx.parts:
        frame = _vector_frame(ctx, reduced)
        # GDAL keys a GeoPackage on a column `fid`, unique and integer: a layer's own
        # FID need not be, so the key takes another name
        frame.to_file(out, layer=reduced.variable, driver="GPKG", FID="gpkg_fid")
    return [out]


def write_shapefile(ctx: WriteContext) -> list[Path]:
    """Write one Shapefile.

    Column names are cut to ten characters and the `.prj` carries the CRS.

    Parameters
    ----------
    ctx : WriteContext
        Request with one field, series or layer.

    Returns
    -------
    list[Path]
        The `.shp` file, in a list of one.
    """
    out = path_of(ctx)
    _short_names(_vector_frame(ctx, ctx.reduced)).to_file(out, driver="ESRI Shapefile")
    return [out]


# -- VTU and msh -----------------------------------------------------------------------------------


def write_vtu(ctx: WriteContext) -> list[Path]:
    """Write the field as cell data of a VTU for ParaView, one file per instant.

    Parameters
    ----------
    ctx : WriteContext
        Request with one field.

    Returns
    -------
    list[Path]
        Files written, one per instant.
    """
    from hydromodpy.mesh.msh import to_vtu

    reduced = ctx.reduced
    array = reduced.data
    values = np.asarray(array.values, dtype=float)
    paths = []
    for k, label in enumerate(reduced.labels):
        cell_data = {}
        if "layer" in array.dims:
            for layer in range(array.sizes["layer"]):
                cell_data[f"{reduced.variable}_l{layer}"] = values[k, layer]
        else:
            cell_data[reduced.variable] = values[k]
        out = path_of(ctx, label)
        to_vtu(ctx.grid, out, cell_data=cell_data)
        paths.append(out)
    return paths


def write_msh(ctx: WriteContext) -> list[Path]:
    """Write the mesh as a gmsh 2.2 ASCII triangulation.

    The line families become named edge groups. It is refused on a mesh that is not a triangulation.

    Parameters
    ----------
    ctx : WriteContext
        Request whose variable is the mesh.

    Returns
    -------
    list[Path]
        The file written, in a list of one.

    Raises
    ------
    ConfigError
        When a cell of the mesh is not a triangle.
    """
    from hydromodpy.mesh.inputs import Triangulation
    from hydromodpy.mesh.msh import write_msh

    grid = ctx.grid
    counts = (np.asarray(grid.cells) >= 0).sum(axis=1)
    if not np.all(counts == 3):
        raise ConfigError(
            f"msh writes a triangulation, this mesh has cells of "
            f"{sorted(set(counts.tolist()))} nodes: use vtu for the cell values",
            code="E101",
        )
    labels = {}
    if grid.faces is not None:
        for name in grid.faces.names:
            rows = grid.faces.family == grid.faces.names.index(name)
            labels[name] = np.column_stack(
                [grid.faces.node_a[rows], grid.faces.node_b[rows]]
            ).astype(np.int64)
    triangulation = Triangulation(
        vertices=np.asarray(grid.vertices, dtype=float)[:, :2],
        triangles=np.asarray(grid.cells, dtype=np.int64)[:, :3],
        edge_labels=labels,
    )
    return [write_msh(path_of(ctx), triangulation)]


def copy_inputs(ctx: WriteContext) -> list[Path]:
    """Copy the files the run read to `inputs/`, each with the note of the data cache beside it.

    The note, `<file>.json`, gives the source, the licence and the unit of a downloaded file.

    Parameters
    ----------
    ctx : WriteContext
        Run and folder of the request.

    Returns
    -------
    list[Path]
        Copies written.

    Raises
    ------
    StoreError
        When a file is gone, or is no more the one the run read.
    """
    root, folder = ctx.run.path.parent.parent, ctx.folder / "inputs"
    written: list[Path] = []
    for row in ctx.run.provenance()["inputs"]:
        source = root / row["path"]  # an absolute path stays itself
        if not source.is_file() or sha256_file(source) != row["sha256"]:
            why = "changed since" if source.is_file() else "is gone"
            raise StoreError(f"{source} {why}, {ctx.run.name} read another file", code="E800")
        target = folder / source.name
        if target in written:  # two sources may give the same name
            target = folder / f"{row['sha256'][:8]}_{source.name}"
        folder.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        written.append(target)
        note = source.with_name(source.name + ".json")
        if note.is_file():
            beside = target.with_name(target.name + ".json")
            # the address of the source may hold the key of an account, and exports are sent
            beside.write_text(without_secrets(note.read_text(encoding="utf-8")), encoding="utf-8")
            written.append(beside)
    return written


FORMATS: dict[str, Format] = {
    "netcdf": Format(
        ".nc",
        ("field",),
        "many",
        (),
        True,
        write_netcdf,
        "A NetCDF (UGRID, CF) of mesh fields, readable by QGIS and xugrid.",
    ),
    "geotiff": Format(
        ".tif",
        ("field", "raster"),
        "one",
        ("field", "raster"),
        False,
        write_geotiff,
        "A GeoTIFF of a mesh field or of a terrain raster, one file per instant.",
    ),
    "csv": Format(
        ".csv",
        ("series", "table"),
        "many",
        (),
        False,
        write_csv,
        "A CSV table: a series (per zone or station) or a table of the run.",
    ),
    "parquet": Format(
        ".parquet",
        ("series", "table", "layer"),
        "many",
        ("layer",),
        False,
        write_parquet,
        "A Parquet table: a series or a table of the run, GeoParquet for a layer.",
    ),
    "geopackage": Format(
        ".gpkg",
        ("field", "series", "layer"),
        "many",
        ("field", "series", "layer"),
        True,
        write_geopackage,
        "A GeoPackage: a layer of the catchment, the cells or the zones of the request.",
    ),
    "shapefile": Format(
        ".shp",
        ("field", "series", "layer"),
        "many",
        ("field", "series", "layer"),
        False,
        write_shapefile,
        "A Shapefile: the content of a GeoPackage, column names cut to ten characters.",
    ),
    "vtu": Format(
        ".vtu",
        ("field",),
        "one",
        (),
        False,
        write_vtu,
        "A VTU for ParaView, one file per instant, the field as cell data.",
    ),
    "msh": Format(
        ".msh",
        ("mesh",),
        "one",
        (),
        False,
        write_msh,
        'The mesh as a gmsh 2.2 triangulation, for `variable = "mesh"`.',
    ),
    "copy": Format(
        "",
        ("inputs",),
        "one",
        (),
        False,
        copy_inputs,
        'The files the run read, as they are, for `variable = "inputs"`.',
    ),
}
"""The export formats, by name. Opened to the entry points of `export.format` by the
`__init__.py` of `runs/`."""
