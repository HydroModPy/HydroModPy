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
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, field_validator

from hydromodpy.call import Call
from hydromodpy.errors import DataError
from hydromodpy.terrain.dem import Raster

from . import cache, france, http
from .lock import key_of, locked_of, reject_frozen
from .rasters import cached_row, declared_crs, first_file
from .source import Loaded, Request, UrlOptions, source, url_source

BRGM_LICENSE = "etalab-2.0"
"""The SPDX licence the BRGM service states, declared at its sources."""

BRGM_CODE_FIELD = "CODE_LEG"
BRGM_1M_URL = "https://infoterre.brgm.fr/telechargements/BDCharm50/FR_vecteur.zip"
BRGM_50K_URL = "https://infoterre.brgm.fr/telechargements/BDCharm50/GEO050K_HARM_{dept}.zip"
FGEOL_LAYER = "S_FGEOL_2154"


class _Base(BaseModel):
    """What every geology source entry reads: the mask, the extent and the cache refresh."""

    model_config = ConfigDict(extra="forbid")

    mask_path: Path | None = Field(None, description="Mask polygon file asked over.")
    extent: Literal["watershed", "study_area"] | None = Field(
        None, description="Ask over the project extent."
    )
    force_refresh: bool = Field(False, description="Download again instead of reading the cache.")


class _Map(_Base):
    """A map read from a file: its code column, its values table and the columns of a csv."""

    code_field: str | None = Field(
        None, description="Column of the zone code of each polygon. Required for a vector file."
    )
    values_table_path: Path | None = Field(
        None, description="CSV with geology_code and description columns, one row per code."
    )
    col_x: str = Field("x", description="Column of the X coordinate in a csv.")
    col_y: str = Field("y", description="Column of the Y coordinate in a csv.")
    col_code: str = Field("geology_code", description="Column of the zone code in a csv.")
    default_crs: str = Field("EPSG:2154", description="CRS of the csv points.")


class GeologyFile(_Map):
    """A geology map of the user: polygons (shp, gpkg, GeoJSON), classes (tif) or points (csv)."""

    source: Literal["file"] = "file"
    path: Path = Field(
        description="Geology file or folder. Relative: project folder, workspace:<name> reads "
        "data/geology/<name>."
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


class GeologyData(BaseModel):
    """[data.geology]: the sources of the geological map."""

    model_config = ConfigDict(extra="forbid")
    sources: list[
        Annotated[
            GeologyFile | GeologyUrl | GeologyBrgm1m | GeologyBrgm50k, Field(discriminator="source")
        ]
    ] = Field(default_factory=lambda: [GeologyBrgm1m()], min_length=1)
    id: str = Field(
        "field_geology",
        pattern=r"^[a-z][a-z0-9_]*$",
        description="Identifier of the geology field.",
    )
    cell_samples_per_axis: int = Field(8, description="Kept at 8, see [domain.supports].")

    @field_validator("cell_samples_per_axis")
    @classmethod
    def _samples_belong_to_the_support(cls, value: int) -> int:
        if value != 8:
            raise ValueError(
                "the samples of a cell belong to the support that reads the map: "
                "set [domain.supports.<id>] default_cell_samples_per_axis"
            )
        return value


@dataclass(frozen=True)
class GeologyLoaded(Loaded):
    """A loaded geology map: its polygons or classes, the code column and the values table."""

    code_field: str = BRGM_CODE_FIELD
    values: dict[str, str] = field(default_factory=dict)  # code to description


def zone_key(code: Any) -> str:
    """One geology code as its zone key: an integral number reads without its decimals.

    `12.0` and `12` are the same zone `"12"`; `"A31"` stays `"A31"`.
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
    """
    values = np.asarray(raster.values)
    valid = np.isfinite(values) & (values > 0)
    if raster.nodata is not None:
        valid &= values != raster.nodata
    return {int(code): zone_key(code) for code in np.unique(values[valid])}


def _bbox_in(bbox: tuple, bbox_crs: str | None, target: Any) -> tuple:
    """The envelope of the box reprojected into `target`: a crop by it drops no needed feature."""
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
    from pyproj import CRS

    return CRS.from_user_input(left) == CRS.from_user_input(right)


def _in_crs(gdf: Any, crs: str | None) -> Any:
    """The polygons in the CRS of the project, where the model samples them."""
    return gdf if crs is None or _same_crs(gdf.crs, crs) else gdf.to_crs(crs)


def _vector(path: Path, code_field: str, request: Request) -> Any:
    """The polygons of a vector file, cropped to the box of the request, with their zone keys.

    The code column is also given under the name `zone_key`, the one the model reads, so a
    vector map feeds the zone supports without a rename on the way.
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
            "Set code_field to one of them",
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
    """The csv points of a file as Voronoi cells that each carry their own code and zone key."""
    import geopandas as gpd
    import pandas as pd
    from shapely import MultiPoint
    from shapely.geometry import Point, box
    from shapely.ops import voronoi_diagram

    cols = [spec.col_x, spec.col_y]
    col_code = spec.col_code
    crs = spec.default_crs
    bbox = None if request.bbox is None else _bbox_in(tuple(request.bbox), request.crs, crs)
    frame = pd.read_csv(str(path))
    for col in (*cols, col_code):
        if col not in frame.columns:
            raise DataError(
                f"column '{col}' not found in {path}. Set col_x, col_y and col_code to "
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
        envelope = multi.convex_hull.buffer(size * 0.1)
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
    """The code to description table of the entry as zone keys, or an empty one."""
    given = spec.values_table_path
    if given is None:
        return {}
    import pandas as pd

    path = given if Path(given).is_absolute() else call.data_root / given
    table = pd.read_csv(path)
    for col in ("geology_code", "description"):
        if col not in table.columns:
            raise DataError(
                f"column '{col}' not found in the values table {path}, which holds "
                f"{list(table.columns)}. Write geology_code and description",
                code="E201",
            )
    return {
        zone_key(code): str(description)
        for code, description in zip(table["geology_code"], table["description"], strict=True)
    }


def read_file(spec: Any, request: Request, call: Call) -> GeologyLoaded:
    """The map of `spec.path`, where it lies, cropped to the box of the request."""
    path = Path(spec.path)
    path = path if path.is_absolute() else call.data_root / path
    if not path.exists():
        raise DataError(f"geology path not found: {path}. Check 'path'", code="E200")
    if path.is_dir():
        path = first_file(path, (".gpkg", ".shp", ".geojson", ".tif", ".tiff", ".csv"), "geology")
    path = path.resolve()
    ext = path.suffix.strip().lower()
    values = _values_table(spec, call)
    if ext in (".shp", ".gpkg", ".geojson", ".json"):
        code = spec.code_field
        if not code:
            raise DataError(
                f"'code_field' is required for a vector geology source ({path.name}). Set it "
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
            "geology", features=gdf, files=(path,), code_field=spec.col_code, values=values
        )
    raise DataError(
        f"unsupported geology format {ext!r}: use a vector (shp, gpkg, geojson), "
        "a raster (tif) or points (csv)",
        code="E201",
    )


geology_file = source("geology", "file", kind="features")(read_file)


def _box_hash(bbox: tuple) -> str:
    """The 8 characters that name a cached BRGM map: the box at 2 decimals."""
    text = f"{bbox[0]:.2f}_{bbox[1]:.2f}_{bbox[2]:.2f}_{bbox[3]:.2f}"
    return hashlib.md5(text.encode()).hexdigest()[:8]


def _write_gpkg(gdf: Any, out: Path) -> None:
    """The frame as a GPKG, written through a part file, in EPSG:2154."""
    gdf = gdf[~gdf.geometry.is_empty & gdf.geometry.notna()].copy()
    if gdf.crs is None:
        gdf = gdf.set_crs("EPSG:2154")
    elif gdf.crs.to_epsg() != 2154:
        gdf = gdf.to_crs("EPSG:2154")
    part = out.with_name(f".{out.name}.{os.getpid()}.part{out.suffix}")
    gdf.to_file(str(part), driver="GPKG", layer=out.stem)
    os.replace(part, out)


def _shapefile(folder: Path) -> Path:
    """The `S_FGEOL_2154` shapefile inside an extracted BRGM archive."""
    found = list(folder.rglob(f"*{FGEOL_LAYER}.shp"))
    if not found:
        raise DataError(f"no *{FGEOL_LAYER}.shp found", code="E204")
    return found[0]


def _clip(gdf: Any, bbox: tuple) -> Any:
    """The frame cropped to a box in EPSG:2154."""
    import geopandas as gpd
    from shapely.geometry import box

    return gpd.clip(gdf, gpd.GeoDataFrame(geometry=[box(*bbox)], crs="EPSG:2154"))


def fetch_brgm_1m(folder: Path, bbox: tuple, call: Call, force: bool = False) -> Path:
    """The 1:1M map cropped to `bbox`, built from the national archive kept in `folder`."""
    import geopandas as gpd
    from filelock import FileLock

    folder.mkdir(parents=True, exist_ok=True)
    national = folder / "geology_brgm_1m_france.gpkg"
    archive = folder / "FR_vecteur.zip"
    with FileLock(f"{archive}.lock"):
        if not national.exists():
            if not archive.exists():
                http.download(call, BRGM_1M_URL, archive)
            with tempfile.TemporaryDirectory(prefix="_brgm_1m_extract_", dir=folder) as unpacked:
                with zipfile.ZipFile(str(archive)) as zf:
                    zf.extractall(unpacked)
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


def _department_gpkg(code: str, folder: Path, call: Call) -> Path | None:
    """The 1:50K map of one department as a GPKG, or None when it cannot be read."""
    from filelock import FileLock

    dept_dir = folder / f"GEO050K_HARM_{code}"
    gpkg = dept_dir / f"geology_50k_{code}.gpkg"
    archive = folder / f"GEO050K_HARM_{code}.zip"
    with FileLock(f"{archive}.lock"):
        if gpkg.exists():
            return gpkg
        if not archive.exists():
            try:
                http.download(call, BRGM_50K_URL.format(dept=code), archive)
            except DataError:
                return None  # a department with no archive is left out
        dept_dir.mkdir(parents=True, exist_ok=True)
        try:
            with zipfile.ZipFile(str(archive)) as zf:
                zf.extractall(str(dept_dir))
        except zipfile.BadZipFile:
            archive.unlink(missing_ok=True)
            return None
        found = list(dept_dir.rglob(f"*{FGEOL_LAYER}.shp"))
        if not found:
            return None
        import geopandas as gpd

        _write_gpkg(gpd.read_file(str(found[0])), gpkg)
    return gpkg


def fetch_brgm_50k(folder: Path, bbox: tuple, call: Call, force: bool = False) -> Path:
    """The 1:50K maps of the departments under `bbox`, merged and cropped to it."""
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
    frames = []
    for code in codes:
        path = _department_gpkg(code, cache_dir, call)
        if path is not None:
            frames.append(gpd.read_file(str(path)))
    if not frames:
        raise DataError(
            f"no 1:50K archive of the departments {codes} could be read. Check the BRGM service",
            code="E204",
        )
    both = gpd.GeoDataFrame(pd.concat(frames, ignore_index=True))
    both = _clip(both, bbox)
    if both.empty:
        raise DataError(
            "no geology feature intersects the requested box after merging", code="E207"
        )
    _write_gpkg(both, merged)
    return merged


def _brgm(name: str, build):
    """One BRGM source: the cached map for the box, else `build` it and record it."""

    @source(
        "geology",
        name,
        period="refused",
        kind="features",
        selectors=("extent",),
        license=BRGM_LICENSE,
    )
    def run(spec: Any, request: Request, call: Call) -> GeologyLoaded:
        """One BRGM source: the cached map for the box, else built and recorded."""
        import geopandas as gpd

        bbox = france.bbox_2154(request.bbox, request.crs)
        locked = locked_of(call)
        row = cached_row(call, "geology", name, bbox, refresh=spec.force_refresh)
        if row is None:
            reject_frozen(
                locked,
                f"forbids a download: {key_of('geology', name, None)} is not in the data cache",
            )
            path = build(request.folder, bbox, call, spec.force_refresh)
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
