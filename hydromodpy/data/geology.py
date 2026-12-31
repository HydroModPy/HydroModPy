"""Geology sources, [data.geology]: a user map, a URL, the BRGM 1:1M and the BRGM 1:50K maps.

A source returns the polygons (`features`, a GeoDataFrame) or the classes (`rasters[0]`) of a
geological map, the column that holds the code of each zone, and a cached BRGM map answers
without a host.
"""

from __future__ import annotations

import hashlib
import os
import tempfile
import zipfile
import zlib
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal

import numpy as np
from pydantic import Field

from hydromodpy.call import Call
from hydromodpy.errors import DataError
from hydromodpy.options import dev, expert, user
from hydromodpy.terrain.dem import Raster

from . import cache, france, http
from .lock import key_of, locked_of, reject_frozen
from .rasters import cached_row, declared_crs, first_file
from .source import (
    CrsOptions,
    DataSection,
    Loaded,
    MaskedOptions,
    PointColumns,
    RefreshOptions,
    Request,
    UrlOptions,
    source,
    url_source,
)

# %% constants
BRGM_LICENSE = "etalab-2.0"
"""The SPDX licence the BRGM service states, declared at its sources."""

BRGM_CODE_FIELD = "CODE_LEG"
BRGM_1M_ARCHIVE = "FR_vecteur.zip"
BRGM_50K_ARCHIVE = "GEO050K_HARM_{dept}.zip"
"""The archives of the BRGM maps, under the address `brgm_maps` of [data.network.addresses]."""
FGEOL_LAYER = "S_FGEOL_2154"


# %% options
class _Base(MaskedOptions, RefreshOptions):
    """What every geology source entry reads: the mask and the cache refresh."""


class _Map(_Base, PointColumns, CrsOptions):
    """A map read from a file: its code column, its labels table and the columns of a csv."""

    code_column: str | None = user(
        None,
        unset="geology_code for CSV points",
        examples=["CODE_LEG"],
        description="Column of the zone code. A vector file needs it.",
    )
    labels: Path | None = user(
        None,
        unset="the codes have no name",
        examples=["data:geology/labels.csv"],
        description="CSV with geology_code and description columns, one row per code.",
    )
    points_margin: float = dev(
        0.1,
        ge=0,
        unit="-",
        description="Margin of the area mapped from CSV points without a box, as a share of "
        "their largest width.",
    )


class GeologyFile(_Map):
    """A geology map of the user: polygons (shp, gpkg, GeoJSON), classes (tif) or points (csv)."""

    source: Literal["file"] = "file"
    path: Path = Field(
        examples=["data:geology/map.gpkg"],
        description="Geology file or folder, relative to the project file, or data:<path>.",
    )


class GeologyUrl(UrlOptions, _Map):
    """A geology map at a URL, downloaded once into the data cache."""

    source: Literal["url"] = "url"


class GeologyBrgm1m(_Base):
    """The BRGM 1:1M national geological map (legend column CODE_LEG)."""

    source: Literal["brgm_1m"] = "brgm_1m"


class GeologyBrgm50k(_Base):
    """The BRGM 1:50K departmental geological maps (legend column CODE_LEG)."""

    source: Literal["brgm_50k"] = "brgm_50k"


class GeologyData(DataSection):
    """[data.geology]: the sources of the geological map."""

    variable: ClassVar[str] = "geology"
    sources: list[
        Annotated[
            GeologyFile | GeologyUrl | GeologyBrgm1m | GeologyBrgm50k, Field(discriminator="source")
        ]
    ] = Field(
        default_factory=lambda: [GeologyBrgm1m()],
        min_length=1,
        examples=[[{"source": "brgm_50k"}]],
        description="Where the geological map comes from. Unset: the BRGM map of France at 1:1 000 000.",
    )
    samples: int = expert(
        8,
        ge=2,
        unit="points",
        description="Points per side of a cell that measure a raster map. More points follow the "
        "classes more closely and take longer.",
    )


# %% codes, classes and CRS
@dataclass(frozen=True)
class GeologyLoaded(Loaded):
    """A loaded geology map: its polygons or classes, the code column and the values table.

    Parameters
    ----------
    code_field : str, optional
        Column of the zone code in the polygons.
    values : dict[str, str], optional
        Description of each code, by zone key.
    samples : int, optional
        Points per side of a cell that measure a raster map.
    """

    code_field: str = BRGM_CODE_FIELD
    values: dict[str, str] = field(default_factory=dict)  # code to description
    samples: int = GeologyData.model_fields["samples"].default


def zone_key(code: Any) -> str:
    """One geology code as its zone key: an integral number reads without its decimals.

    `12.0` and `12` are the same zone `"12"`; `"A31"` stays `"A31"`.

    Parameters
    ----------
    code : Any
        Geology code, number or text.

    Returns
    -------
    str
        The zone key.
    """
    if isinstance(code, (int, np.integer)) and not isinstance(code, bool):
        return str(int(code))
    if isinstance(code, (float, np.floating)):
        value = float(code)
        return str(int(value)) if np.isfinite(value) and value.is_integer() else str(value)
    return str(code).strip()


def classes_of(raster: Raster) -> dict[int, str]:
    """The classes of a raster geology map: each valid positive code to its zone key.

    No-data, non-finite and codes at or below 0 name no zone: a class raster support assigns
    them none.

    Parameters
    ----------
    raster : Raster
        Raster geology map. From `Loaded.rasters` or set in `figures.site._geology_on`.

    Returns
    -------
    dict[int, str]
        Zone key of each code.
    """
    values = np.asarray(raster.values)
    valid = np.isfinite(values) & (values > 0)
    if raster.nodata is not None:
        valid &= values != raster.nodata
    return {int(code): zone_key(code) for code in np.unique(values[valid])}


def _bbox_in(bbox: tuple, bbox_crs: str | None, target: Any) -> tuple:
    """The envelope of the box reprojected into `target`: a crop by it drops no needed feature.

    Parameters
    ----------
    bbox : tuple
        Box (xmin, ymin, xmax, ymax) in `bbox_crs`.
    bbox_crs : str | None
        CRS of the box, None to keep it as it is.
    target : Any
        CRS of the result, None to keep the box. Set in `data.geology._points` or
        `data.geology._vector`.

    Returns
    -------
    tuple
        Box (xmin, ymin, xmax, ymax) in `target`.
    """
    if bbox_crs is None or target is None:
        return tuple(bbox)
    from pyproj import CRS

    if CRS.from_user_input(bbox_crs) == CRS.from_user_input(target):
        return tuple(bbox)
    import geopandas as gpd
    from shapely.geometry import box

    out = gpd.GeoSeries([box(*bbox)], crs=bbox_crs).to_crs(target)
    return tuple(float(v) for v in out.total_bounds)


def _same_crs(left: Any, right: Any) -> bool:
    """Tell whether two CRS are equal.

    Parameters
    ----------
    left : Any
        CRS in any form pyproj reads.
    right : Any
        CRS in any form pyproj reads.

    Returns
    -------
    bool
        True when they are equal.
    """
    from pyproj import CRS

    return CRS.from_user_input(left) == CRS.from_user_input(right)


def _in_crs(gdf: Any, crs: str | None) -> Any:
    """The polygons in the CRS of the project, where the model samples them.

    Parameters
    ----------
    gdf : Any
        Polygons of the map (GeoDataFrame).
    crs : str | None
        CRS of the project, None to keep theirs.

    Returns
    -------
    Any
        Polygons in `crs`.
    """
    return gdf if crs is None or _same_crs(gdf.crs, crs) else gdf.to_crs(crs)


# %% source: file
def _vector(path: Path, code_field: str, request: Request) -> Any:
    """The polygons of a vector file, cropped to the box of the request, with their zone keys.

    The code column is also given under the name `zone_key`, the one the model reads, so a
    vector map feeds the zone supports without a rename on the way.

    Parameters
    ----------
    path : Path
        Vector file of the map. Set in `data.geology.read_file`.
    code_field : str
        Column of the zone code, from `[data.geology]`.
    request : Request
        Box and CRS asked.

    Returns
    -------
    Any
        Cropped polygons (GeoDataFrame) with a `zone_key` column, in the CRS of the request.

    Raises
    ------
    DataError
        When the file is empty, misses the column or does not meet the box.
    """
    import geopandas as gpd
    from shapely.geometry import box

    gdf = gpd.read_file(str(path))
    if gdf.empty:
        raise DataError(f"the geology file {path} is empty. Check the file", code="E201")
    gdf = gdf[~gdf.geometry.is_empty & gdf.geometry.notna()].copy()
    if code_field not in gdf.columns:
        raise DataError(
            f"column '{code_field}' not found in {path}, it holds {list(gdf.columns)}. "
            "Set code_column to one of them",
            code="E201",
        )
    gdf["zone_key"] = [zone_key(code) for code in gdf[code_field]]
    crs = declared_crs(gdf.crs, path, "geology")
    if request.bbox is not None:
        bbox = _bbox_in(tuple(request.bbox), request.crs, gdf.crs)
        gdf = gpd.clip(gdf, gpd.GeoDataFrame(geometry=[box(*bbox)], crs=gdf.crs))
        if gdf.empty:
            raise DataError(
                f"no geology feature of {path.name} intersects the box "
                f"{tuple(round(v, 1) for v in bbox)} (in {crs}, the CRS of the file). "
                "Check the box or the file",
                code="E201",
            )
    return _in_crs(gdf, request.crs)


def _raster(path: Path, crs: str | None) -> Raster:
    """Band 1 of a raster geology file in the CRS of the project, each class kept whole.

    A file that declares no CRS is refused.

    Parameters
    ----------
    path : Path
        Raster file of the map. Set in `data.geology.read_file`.
    crs : str | None
        CRS of the project, None to keep the one of the file.

    Returns
    -------
    Raster
        Classes, reprojected by nearest neighbour when the CRS differ.
    """
    import rasterio
    from rasterio.enums import Resampling
    from rasterio.warp import calculate_default_transform, reproject

    with rasterio.open(str(path)) as src:
        own = declared_crs(src.crs, path, "geology")
        classes = src.read(1)
        if crs is None or _same_crs(own, crs):
            return Raster(classes, tuple(src.transform)[:6], own, src.nodata)
        moved, width, height = calculate_default_transform(
            src.crs, crs, src.width, src.height, *src.bounds
        )
        nodata = 0 if src.nodata is None else src.nodata  # a code of 0 names no zone
        out = np.full((height, width), nodata, dtype=classes.dtype)
        reproject(
            classes,
            out,
            src_transform=src.transform,
            src_crs=src.crs,
            src_nodata=src.nodata,
            dst_transform=moved,
            dst_crs=crs,
            dst_nodata=nodata,
            resampling=Resampling.nearest,
        )
        return Raster(out, tuple(moved)[:6], crs, nodata)


def _points(path: Path, spec: Any, request: Request) -> Any:
    """The csv points of a file as Voronoi cells that each carry their own code and zone key.

    Parameters
    ----------
    path : Path
        CSV file of points. Set in `data.geology.read_file`.
    spec : Any
        Columns, CRS and margin of the points, from `[data.geology]`.
    request : Request
        Box and CRS asked.

    Returns
    -------
    Any
        Voronoi cells (GeoDataFrame) in the CRS of the request.

    Raises
    ------
    DataError
        When a column is missing or no row is valid.
    """
    import geopandas as gpd
    import pandas as pd
    from shapely import MultiPoint
    from shapely.geometry import Point, box
    from shapely.ops import voronoi_diagram

    cols = [spec.x_column, spec.y_column]
    col_code = spec.code_column or "geology_code"
    crs = spec.crs or "EPSG:2154"
    bbox = None if request.bbox is None else _bbox_in(tuple(request.bbox), request.crs, crs)
    frame = pd.read_csv(str(path))
    for col in (*cols, col_code):
        if col not in frame.columns:
            raise DataError(
                f"column '{col}' not found in {path}. Set x_column, y_column and code_column to "
                "the columns of the file",
                code="E201",
            )
    frame = frame.dropna(subset=[*cols, col_code])
    if frame.empty:
        raise DataError(f"no valid row in {path}. Check the file", code="E201")
    points = [
        Point(float(x), float(y)) for x, y in zip(frame[cols[0]], frame[cols[1]], strict=False)
    ]
    codes = frame[col_code].tolist()
    multi = MultiPoint(points)
    if bbox is not None:
        envelope = box(*bbox)
    else:
        size = max(multi.bounds[2] - multi.bounds[0], multi.bounds[3] - multi.bounds[1])
        envelope = multi.convex_hull.buffer(size * spec.points_margin)
    rows = []
    for poly in voronoi_diagram(multi, envelope=envelope).geoms:
        centre = poly.centroid
        nearest = int(np.argmin([centre.distance(p) for p in points]))
        code = zone_key(codes[nearest])
        rows.append({"geometry": poly, col_code: codes[nearest], "zone_key": code})
    gdf = gpd.GeoDataFrame(rows, crs=crs)
    if bbox is not None:
        gdf = gpd.clip(gdf, gpd.GeoDataFrame(geometry=[box(*bbox)], crs=crs))
    return _in_crs(gdf, request.crs)


def _values_table(spec: Any, call: Call) -> dict[str, str]:
    """The code to description table of the entry as zone keys, or an empty one.

    Parameters
    ----------
    spec : Any
        Entry of `[data.geology]`, whose `labels` names the CSV.
    call : Call
        Its root resolves a relative path.

    Returns
    -------
    dict[str, str]
        Description of each zone key, empty without `labels`.

    Raises
    ------
    DataError
        When `geology_code` or `description` is missing.
    """
    given = spec.labels
    if given is None:
        return {}
    import pandas as pd

    path = given if Path(given).is_absolute() else call.root / given
    table = pd.read_csv(path)
    for col in ("geology_code", "description"):
        if col not in table.columns:
            raise DataError(
                f"column '{col}' not found in the labels table {path}, which holds "
                f"{list(table.columns)}. Write geology_code and description",
                code="E201",
            )
    return {
        zone_key(code): str(description)
        for code, description in zip(table["geology_code"], table["description"], strict=True)
    }


def read_file(spec: Any, request: Request, call: Call) -> GeologyLoaded:
    """The map of `spec.path`, where it lies, cropped to the box of the request.

    Parameters
    ----------
    spec : Any
        Path, code column and labels of the map, from `[data.geology]`.
    request : Request
        Box and CRS asked.
    call : Call
        Its root resolves a relative path.

    Returns
    -------
    GeologyLoaded
        Polygons or classes of the map.

    Raises
    ------
    DataError
        When the path, the format or the code column is refused.
    """
    path = Path(spec.path)
    path = path if path.is_absolute() else call.root / path
    if not path.exists():
        raise DataError(f"geology path not found: {path}. Check 'path'", code="E200")
    if path.is_dir():
        path = first_file(path, (".gpkg", ".shp", ".geojson", ".tif", ".tiff", ".csv"), "geology")
    path = path.resolve()
    ext = path.suffix.strip().lower()
    values = _values_table(spec, call)
    if ext in (".shp", ".gpkg", ".geojson", ".json"):
        code = spec.code_column
        if not code:
            raise DataError(
                f"'code_column' is required for a vector geology source ({path.name}). Set it "
                "to the column that holds the geology codes",
                code="E200",
            )
        gdf = _vector(path, code, request)
        return GeologyLoaded("geology", features=gdf, files=(path,), code_field=code, values=values)
    if ext in (".tif", ".tiff"):
        return GeologyLoaded(
            "geology", rasters=(_raster(path, request.crs),), files=(path,), values=values
        )
    if ext == ".csv":
        gdf = _points(path, spec, request)
        return GeologyLoaded(
            "geology",
            features=gdf,
            files=(path,),
            code_field=spec.code_column or "geology_code",
            values=values,
        )
    raise DataError(
        f"unsupported geology format {ext!r}: use a vector (shp, gpkg, geojson), "
        "a raster (tif) or points (csv)",
        code="E201",
    )


geology_file = source("geology", "file", kind="features")(read_file)


# %% the archives of the BRGM
def _box_hash(bbox: tuple) -> str:
    """The 8 characters that name a cached BRGM map: the box at 2 decimals.

    Parameters
    ----------
    bbox : tuple
        Box (xmin, ymin, xmax, ymax).

    Returns
    -------
    str
        First 8 hex digits of the MD5 of the box at 2 decimals.
    """
    text = f"{bbox[0]:.2f}_{bbox[1]:.2f}_{bbox[2]:.2f}_{bbox[3]:.2f}"
    return hashlib.md5(text.encode()).hexdigest()[:8]


def _write_gpkg(gdf: Any, out: Path) -> None:
    """The frame as a GPKG, written through a part file, in EPSG:2154.

    Parameters
    ----------
    gdf : Any
        Polygons to write (GeoDataFrame), taken as EPSG:2154 without a CRS.
    out : Path
        GPKG file.
    """
    gdf = gdf[~gdf.geometry.is_empty & gdf.geometry.notna()].copy()
    if gdf.crs is None:
        gdf = gdf.set_crs("EPSG:2154")
    elif gdf.crs.to_epsg() != 2154:
        gdf = gdf.to_crs("EPSG:2154")
    part = out.with_name(f".{out.name}.{os.getpid()}.part{out.suffix}")
    gdf.to_file(str(part), driver="GPKG", layer=out.stem)
    part.replace(out)


def _shapefile(folder: Path) -> Path:
    """The `S_FGEOL_2154` shapefile inside an extracted BRGM archive.

    Parameters
    ----------
    folder : Path
        Folder of an extracted BRGM archive. Set in `data.geology.fetch_brgm_1m`.

    Returns
    -------
    Path
        Path of the shapefile.

    Raises
    ------
    DataError
        When there is none.
    """
    found = list(folder.rglob(f"*{FGEOL_LAYER}.shp"))
    if not found:
        raise DataError(f"no *{FGEOL_LAYER}.shp found", code="E204")
    return found[0]


def _clip(gdf: Any, bbox: tuple) -> Any:
    """The frame cropped to a box in EPSG:2154.

    Parameters
    ----------
    gdf : Any
        Polygons in EPSG:2154 (GeoDataFrame). Set in `data.geology.fetch_brgm_1m` or
        `data.geology.fetch_brgm_50k`.
    bbox : tuple
        Box (xmin, ymin, xmax, ymax) in EPSG:2154, in m.

    Returns
    -------
    Any
        Cropped polygons.
    """
    import geopandas as gpd
    from shapely.geometry import box

    return gpd.clip(gdf, gpd.GeoDataFrame(geometry=[box(*bbox)], crs="EPSG:2154"))


def _brgm_archive(archive: Path, call: Call, into: Path) -> None:
    """Unpack an archive of the BRGM, downloaded unless a good one is there.

    The site answers with a page, and no error, when it is under maintenance: nothing of it is kept.

    Parameters
    ----------
    archive : Path
        File of the archive in the cache, named as on the site. Set in `data.geology.fetch_brgm_1m`
        or `data.geology._department_gpkg`.
    call : Call
        Bounds and addresses of the download.
    into : Path
        Folder that receives the files of the archive.

    Raises
    ------
    DataError
        When the download fails, or gives something else than a whole zip file.
    """
    url, words = f"{http.network_of(call).addresses.brgm_maps}/{archive.name}", ""
    if not zipfile.is_zipfile(archive):
        archive.unlink(missing_ok=True)
        got = http.download(call, url, archive)
        words = http.first_words(archive, got.content_type)
    try:
        with zipfile.ZipFile(archive) as packed:
            packed.extractall(into)
    except (zipfile.BadZipFile, zlib.error, EOFError) as error:
        archive.unlink()
        raise DataError(
            f"{url} gave no whole zip file, the site may be under maintenance"
            + (f". It says: {words}" if words else "")
            + ". Nothing was kept, run again later",
            code="E204",
        ) from error


# %% source: BRGM 1:1M
def fetch_brgm_1m(folder: Path, bbox: tuple, call: Call, force: bool = False) -> Path:
    """The 1:1M map cropped to `bbox`, built from the national archive kept in `folder`.

    Parameters
    ----------
    folder : Path
        Cache folder of the geology, which keeps the national archive.
    bbox : tuple
        Box (xmin, ymin, xmax, ymax) in EPSG:2154, in m.
    call : Call
        Bounds and addresses of the download.
    force : bool, optional
        Crop again when the cropped file exists.

    Returns
    -------
    Path
        Path of the cropped GPKG.

    Raises
    ------
    DataError
        When no feature meets the box, or the archive holds no layer.
    """
    import geopandas as gpd
    from filelock import FileLock

    folder.mkdir(parents=True, exist_ok=True)
    national = folder / "geology_brgm_1m_france.gpkg"
    archive = folder / BRGM_1M_ARCHIVE
    with FileLock(f"{archive}.lock"):
        if not national.exists():
            with tempfile.TemporaryDirectory(prefix="_brgm_1m_extract_", dir=folder) as unpacked:
                _brgm_archive(archive, call, Path(unpacked))
                import geopandas as gpd

                _write_gpkg(gpd.read_file(str(_shapefile(Path(unpacked)))), national)
    cropped = folder / f"geology_brgm_1m_{_box_hash(bbox)}.gpkg"
    if force or not cropped.exists():
        gdf = _clip(gpd.read_file(str(national)), bbox)
        if gdf.empty:
            raise DataError(
                f"no feature of the 1:1M map intersects the box {tuple(round(v) for v in bbox)}. "
                "Check the extent",
                code="E207",
            )
        _write_gpkg(gdf, cropped)
    return cropped


# %% source: BRGM 1:50K
def _department_gpkg(code: str, folder: Path, call: Call) -> Path:
    """The 1:50K map of one department as a GPKG. A map that misses one is no map.

    Parameters
    ----------
    code : str
        Code of the department, from `data.france.departments_in_bbox`.
    folder : Path
        Folder of the departmental maps. Set in `data.geology.fetch_brgm_50k`.
    call : Call
        Bounds and addresses of the download.

    Returns
    -------
    Path
        Path of the GPKG.

    Raises
    ------
    DataError
        When the download fails or the archive is not usable.
    """
    from filelock import FileLock

    dept_dir = folder / f"GEO050K_HARM_{code}"
    gpkg = dept_dir / f"geology_50k_{code}.gpkg"
    archive = folder / BRGM_50K_ARCHIVE.format(dept=code)
    with FileLock(f"{archive}.lock"):
        if gpkg.exists():
            return gpkg
        dept_dir.mkdir(parents=True, exist_ok=True)
        try:
            _brgm_archive(archive, call, dept_dir)
        except DataError as error:
            raise DataError(
                f"the 1:50K map of department {code} could not be downloaded "
                f"({error.message}). Run again later, or use source = 'brgm_1m'",
                code=error.code,
            ) from error
        found = list(dept_dir.rglob(f"*{FGEOL_LAYER}.shp"))
        if not found:
            raise DataError(
                f"the 1:50K archive of department {code} holds no {FGEOL_LAYER} layer. "
                "Use source = 'brgm_1m'",
                code="E204",
            )
        import geopandas as gpd

        _write_gpkg(gpd.read_file(str(found[0])), gpkg)
    return gpkg


def fetch_brgm_50k(folder: Path, bbox: tuple, call: Call, force: bool = False) -> Path:
    """The 1:50K maps of the departments under `bbox`, merged and cropped to it.

    Parameters
    ----------
    folder : Path
        Cache folder of the geology.
    bbox : tuple
        Box (xmin, ymin, xmax, ymax) in EPSG:2154, in m.
    call : Call
        Bounds and addresses of the downloads.
    force : bool, optional
        Merge again when the merged file exists.

    Returns
    -------
    Path
        Path of the merged GPKG.

    Raises
    ------
    DataError
        When the box meets no department or no feature.
    """
    import geopandas as gpd
    import pandas as pd

    folder.mkdir(parents=True, exist_ok=True)
    merged = folder / f"geology_brgm_50k_{_box_hash(bbox)}.gpkg"
    if merged.exists() and not force:
        return merged
    codes = france.departments_in_bbox(bbox)
    if not codes:
        raise DataError(
            f"no French department meets the box {tuple(round(v) for v in bbox)}. "
            "The 1:50K covers France only",
            code="E207",
        )
    cache_dir = folder / "departments_50k"
    cache_dir.mkdir(parents=True, exist_ok=True)
    frames = [gpd.read_file(str(_department_gpkg(code, cache_dir, call))) for code in codes]
    both = gpd.GeoDataFrame(pd.concat(frames, ignore_index=True))
    both = _clip(both, bbox)
    if both.empty:
        raise DataError(
            "no geology feature intersects the requested box after merging", code="E207"
        )
    _write_gpkg(both, merged)
    return merged


# %% registry
def _brgm(name: str, build):
    """One BRGM source: the cached map for the box, else `build` it and record it.

    Parameters
    ----------
    name : str
        Name of the BRGM source, `brgm_1m` or `brgm_50k`.
    build : callable
        Function that builds the map of a box, such as `data.geology.fetch_brgm_1m`.

    Returns
    -------
    callable
        Source function registered under `geology`.
    """

    @source(
        "geology",
        name,
        period="refused",
        kind="features",
        selectors=("extent",),
        license=BRGM_LICENSE,
    )
    def run(spec: Any, request: Request, call: Call) -> GeologyLoaded:
        """One BRGM source: the cached map for the box, else built and recorded.

        Parameters
        ----------
        spec : Any
            Entry of `[data.geology]`, with `refresh`.
        request : Request
            Box and CRS asked, and the cache folder.
        call : Call
            Bounds, data folder and lockfile of the run.

        Returns
        -------
        GeologyLoaded
            Polygons of the map in the CRS of the request.
        """
        import geopandas as gpd

        bbox = france.bbox_2154(request.bbox, request.crs)
        locked = locked_of(call)
        row = cached_row(call, "geology", name, bbox, refresh=spec.refresh)
        if row is None:
            reject_frozen(
                locked,
                f"forbids a download: {key_of('geology', name, None)} is not in the data cache",
            )
            path = build(request.folder, bbox, call, spec.refresh)
            row = cache.record(
                call.data_root,
                path,
                variable="geology",
                source=name,
                bbox=bbox,
                crs="EPSG:2154",
                license=BRGM_LICENSE,
                fetched_at=datetime.now(UTC),
                locked=locked,
            )
            cache.subsume(call.data_root, row)
        else:
            path = row.path
        features = gpd.read_file(str(path))
        features["zone_key"] = [zone_key(code) for code in features[BRGM_CODE_FIELD]]
        return GeologyLoaded(
            "geology",
            features=_in_crs(features, request.crs),
            files=(path,),
            code_field=BRGM_CODE_FIELD,
        )

    return run


geology_brgm_1m = _brgm("brgm_1m", fetch_brgm_1m)
geology_brgm_50k = _brgm("brgm_50k", fetch_brgm_50k)

SOURCES = {
    "geology_file": geology_file,
    "geology_url": url_source("geology", read_file),
    "geology_brgm_1m": geology_brgm_1m,
    "geology_brgm_50k": geology_brgm_50k,
}
SECTIONS = {"geology": GeologyData}
