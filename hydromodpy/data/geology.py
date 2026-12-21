"""Geology sources, [data.geology]: a user map, a URL, the BRGM 1:1M and the BRGM 1:50K maps.

A source returns the polygons (`features`, a GeoDataFrame) or the classes (`rasters[0]`) of a
geological map and the column that holds the code of each zone. `geology_grid` then encodes
a loaded map on the raster of the domain: one positive integer class per zone, 0 where
there is none, and the table class to zone key.

v2: data/variables/geology/{config,custom,field,io,processing,variable}.py and
apis/{brgm_1m,brgm_50k,fgeol}.py.
"""

from __future__ import annotations

import hashlib
import os
import tempfile
import time
import zipfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field

from hydromodpy.call import Call
from hydromodpy.errors import DataError
from hydromodpy.terrain.dem import Raster

from . import cache, france, http
from .lock import locked_of, reject_frozen_download
from .source import LICENCES, Loaded, Request, UrlOptions, source, url_source

BRGM_CODE_FIELD = "CODE_LEG"
BRGM_1M_URL = "https://infoterre.brgm.fr/telechargements/BDCharm50/FR_vecteur.zip"
BRGM_50K_URL = "https://infoterre.brgm.fr/telechargements/BDCharm50/GEO050K_HARM_{dept}.zip"
FGEOL_LAYER = "S_FGEOL_2154"


# -- options ----------------------------------------------------------------------------------


class _Base(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mask_path: Path | None = Field(
        None, description="Polygon file (shp, gpkg, GeoJSON) whose extent the source is asked over."
    )
    extent: Literal["watershed", "study_area"] | None = Field(
        None, description="Ask over the project extent. Only whether it is set matters."
    )
    force_refresh: bool = Field(False, description="Download again instead of reading the cache.")


class GeologyFile(_Base):
    """A geology map: polygons (shp, gpkg, GeoJSON), classes (tif) or points (csv)."""

    source: Literal["file"] = "file"
    path: Path = Field(
        description="Geology file or folder. Relative: project folder, workspace:<name> reads data/<variable>/<name>."
    )
    code_field: str | None = Field(
        None, description="Column of the zone code of a vector file. Required for a vector."
    )
    values_table_path: Path | None = Field(
        None, description="CSV with the columns geology_code and description."
    )
    col_x: str = Field("x", description="Column of the X coordinate in a csv.")
    col_y: str = Field("y", description="Column of the Y coordinate in a csv.")
    col_code: str = Field("geology_code", description="Column of the zone code in a csv.")
    default_crs: str = Field("EPSG:2154", description="CRS of the csv points.")


class GeologyUrl(UrlOptions, _Base):
    """A remote geology file, pinned by its sha256 when `https` is not used."""

    source: Literal["url"] = "url"
    code_field: str | None = Field(None, description="Column of the zone code of a vector file.")
    values_table_path: Path | None = Field(
        None, description="CSV with the columns geology_code and description."
    )


class GeologyBrgm1m(_Base):
    """The BRGM 1:1M national geological map (legend column CODE_LEG)."""

    source: Literal["brgm_1m"] = "brgm_1m"


class GeologyBrgm50k(_Base):
    """The BRGM 1:50K departmental geological maps (legend column CODE_LEG)."""

    source: Literal["brgm_50k"] = "brgm_50k"


class GeologyData(BaseModel):
    """[data.geology]"""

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
    cell_samples_per_axis: int = Field(
        8, ge=2, description="Sub-samples per cell axis when a raster map is projected on cells."
    )


@dataclass(frozen=True)
class GeologyLoaded(Loaded):
    """A loaded map: polygons in `features` or one class raster in `rasters`."""

    code_field: str = BRGM_CODE_FIELD
    values: dict[str, str] = field(default_factory=dict)  # code to description


# -- user file and url -------------------------------------------------------------------------


def _find_in_folder(folder: Path) -> Path:
    for ext in (".gpkg", ".shp", ".geojson", ".tif", ".tiff", ".csv"):
        found = [p for p in sorted(folder.glob(f"*{ext}")) if p.stem.upper() != "EXAMPLE"]
        if found:
            return found[0]
    raise DataError(
        f"no geology file (shp, gpkg, GeoJSON, tif, csv) found in {folder}. Point 'path' at it",
        code="E200",
    )


def _declared(crs: Any, path: Path) -> str:
    text = "" if crs is None else str(crs).strip()
    if not text:
        raise DataError(
            f"geology: {path} declares no CRS, and HydroModPy does not guess one. Write the CRS "
            "into the file (a .prj beside a shapefile, ogr2ogr -a_srs for another vector)",
            code="E201",
        )
    return text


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


def _vector(path: Path, code_field: str, request: Request) -> Any:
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
    crs = _declared(gdf.crs, path)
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
    return gdf


def _raster(path: Path) -> Raster:
    import rasterio

    with rasterio.open(str(path)) as src:
        crs = _declared(src.crs, path)
        return Raster(src.read(1), tuple(src.transform)[:6], crs, src.nodata)


def _points(path: Path, spec: Any, request: Request) -> Any:
    """Voronoi cells of the csv points, each with the code of its point."""
    import geopandas as gpd
    import pandas as pd
    from shapely import MultiPoint
    from shapely.geometry import Point, box
    from shapely.ops import voronoi_diagram

    cols = [getattr(spec, k, d) for k, d in (("col_x", "x"), ("col_y", "y"))]
    col_code = getattr(spec, "col_code", "geology_code")
    crs = getattr(spec, "default_crs", "EPSG:2154")
    bbox = None if request.bbox is None else _bbox_in(tuple(request.bbox), request.crs, crs)
    frame = pd.read_csv(str(path))
    for col in (*cols, col_code):
        if col not in frame.columns:
            raise DataError(
                f"column '{col}' not found in {path}, it holds {list(frame.columns)}. "
                "Set col_x, col_y and col_code",
                code="E201",
            )
    frame = frame.dropna(subset=[*cols, col_code])
    if frame.empty:
        raise DataError(f"no valid row in {path}. Check the file", code="E201")
    points = [
        Point(float(x), float(y)) for x, y in zip(frame[cols[0]], frame[cols[1]], strict=False)
    ]
    codes = frame[col_code].astype(str).tolist()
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
        rows.append({"geometry": poly, col_code: codes[nearest]})
    gdf = gpd.GeoDataFrame(rows, crs=crs)
    if bbox is not None:
        gdf = gpd.clip(gdf, gpd.GeoDataFrame(geometry=[box(*bbox)], crs=crs))
    return gdf


def _values_table(spec: Any, call: Call) -> dict[str, str]:
    given = getattr(spec, "values_table_path", None)
    if given is None:
        return {}
    import pandas as pd

    path = given if Path(given).is_absolute() else call.data_root / given
    table = pd.read_csv(path)
    for col in ("geology_code", "description"):
        if col not in table.columns:
            raise DataError(
                f"column '{col}' not found in {path}, it holds {list(table.columns)}", code="E201"
            )
    return {
        str(c): str(d) for c, d in zip(table["geology_code"], table["description"], strict=True)
    }


def read_file(spec: Any, request: Request, call: Call) -> GeologyLoaded:
    """The map of `spec.path`, where it lies, cropped to the box of the request."""
    path = Path(spec.path)
    path = path if path.is_absolute() else call.data_root / path
    if not path.exists():
        raise DataError(f"geology path not found: {path}. Check 'path'", code="E200")
    path = (_find_in_folder(path) if path.is_dir() else path).resolve()
    ext = path.suffix.strip().lower()
    values = _values_table(spec, call)
    if ext in (".shp", ".gpkg", ".geojson", ".json"):
        code = getattr(spec, "code_field", None)
        if not code:
            raise DataError(
                f"'code_field' is required for a vector geology source ({path.name}). Set it "
                "to the column that holds the geology codes",
                code="E200",
            )
        gdf = _vector(path, code, request)
        return GeologyLoaded("geology", features=gdf, files=(path,), code_field=code, values=values)
    if ext in (".tif", ".tiff"):
        return GeologyLoaded("geology", rasters=(_raster(path),), files=(path,), values=values)
    if ext == ".csv":
        gdf = _points(path, spec, request)
        code = getattr(spec, "col_code", "geology_code")
        return GeologyLoaded("geology", features=gdf, files=(path,), code_field=code, values=values)
    raise DataError(
        f"unsupported geology format {ext!r}. Use .shp, .gpkg, .geojson, .tif or .csv", code="E201"
    )


geology_file = source("geology", "file", kind="features")(read_file)


# -- BRGM maps ---------------------------------------------------------------------------------


def _no_host(spec: Any) -> tuple[str, ...]:
    """A cache hit needs no host. `http` checks the host of each real request."""
    return ()


def _box_hash(bbox: tuple) -> str:
    text = f"{bbox[0]:.2f}_{bbox[1]:.2f}_{bbox[2]:.2f}_{bbox[3]:.2f}"
    return hashlib.md5(text.encode()).hexdigest()[:8]


def _shapefile(folder: Path) -> Path:
    found = list(folder.rglob(f"*{FGEOL_LAYER}.shp"))
    if not found:
        raise DataError(
            f"no *{FGEOL_LAYER}.shp found in {folder}. The archive is not a BRGM map", code="E204"
        )
    return found[0]


def _to_gpkg(shp: Path, out: Path) -> None:
    import geopandas as gpd

    gdf = gpd.read_file(str(shp))
    gdf = gdf[~gdf.geometry.is_empty & gdf.geometry.notna()].copy()
    if gdf.crs is not None and gdf.crs.to_epsg() != 2154:
        gdf = gdf.to_crs("EPSG:2154")
    _write_gpkg(gdf, out)


def _write_gpkg(gdf: Any, out: Path) -> None:
    part = out.with_name(f".{out.name}.{os.getpid()}.part{out.suffix}")
    gdf.to_file(str(part), driver="GPKG", layer=out.stem)
    os.replace(part, out)


def _clip(gdf: Any, bbox: tuple) -> Any:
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
            with tempfile.TemporaryDirectory(prefix="_brgm_1m_extract_", dir=folder) as tmp:
                with zipfile.ZipFile(str(archive)) as zf:
                    zf.extractall(tmp)
                _to_gpkg(_shapefile(Path(tmp)), national)
    cropped = folder / f"geology_brgm_1m_{_box_hash(bbox)}.gpkg"
    if force or not cropped.exists():
        gdf = _clip(gpd.read_file(str(national)), bbox)
        if gdf.empty:
            raise DataError(
                "no feature of the 1:1M map intersects the requested box. Check the box and its CRS",
                code="E207",
            )
        _write_gpkg(gdf, cropped)
    return cropped


def _department_gpkg(code: str, folder: Path, call: Call) -> Path | None:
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
                return None  # a department with no archive is left out, as the v2 did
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
        _to_gpkg(found[0], gpkg)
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
            f"no department found overlapping the box {bbox}. Give the box in EPSG:2154",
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
            f"no 1:50K geology could be downloaded for the departments {codes}. Try again later",
            code="E204",
        )
    both = gpd.GeoDataFrame(pd.concat(frames, ignore_index=True))
    if both.crs is None:
        both = both.set_crs("EPSG:2154")
    both = _clip(both, bbox)
    if both.empty:
        raise DataError(
            "no geology feature intersects the requested box after merging", code="E207"
        )
    _write_gpkg(both, merged)
    return merged


def _brgm(name: str, build):
    @source(
        "geology", name, hosts=_no_host, period="refused", kind="features", selectors=("extent",)
    )
    def run(spec: Any, request: Request, call: Call) -> GeologyLoaded:
        import geopandas as gpd

        bbox = france.bbox_2154(request.bbox, request.crs)
        locked = locked_of(call)
        entered = time.time_ns()
        index = cache.scan(call.data_root)
        row = (
            None
            if spec.force_refresh
            else cache.find(index, "geology", name, bbox=bbox, locked=locked)
        )
        if row is not None and cache.is_stale(row):
            cache.forget(row)
            row = None
        if row is not None:
            path = row.path
        else:
            reject_frozen_download(
                locked,
                variable="geology",
                source=name,
                station_id=None,
                detail="is not in the data cache",
            )
            path = build(request.folder, bbox, call, spec.force_refresh)
            row = cache.record(
                call.data_root,
                path,
                variable="geology",
                source=name,
                bbox=bbox,
                crs="EPSG:2154",
                license=LICENCES.get(name),
                fetched_at=datetime.now(UTC),
                locked=locked,
            )
            cache.subsume(call.data_root, row, since_ns=entered)
        return GeologyLoaded(
            "geology", features=gpd.read_file(str(path)), files=(path,), code_field=BRGM_CODE_FIELD
        )

    return run


geology_brgm_1m = _brgm("brgm_1m", fetch_brgm_1m)
geology_brgm_50k = _brgm("brgm_50k", fetch_brgm_50k)


# -- the field on the raster of the domain ---------------------------------------------------------


def zone_key(raw: Any) -> str:
    """A stable text key for a raw code: 12, 12.0 and "12" give "12"."""
    if isinstance(raw, int | np.integer):
        return str(int(raw))
    if isinstance(raw, float | np.floating):
        value = float(raw)
        return str(int(value)) if np.isfinite(value) and value.is_integer() else str(value)
    return str(raw).strip()


def encode_classes(
    raw: np.ndarray, nodata: float | None = None
) -> tuple[np.ndarray, dict[int, str]]:
    """Positive classes (1, 2, ...) by increasing raw value, 0 for no-data, and the class table."""
    raw_f = np.asarray(raw).astype(float)
    valid = np.isfinite(raw_f)
    if nodata is not None and np.isfinite(float(nodata)):
        valid &= raw_f != float(nodata)
    encoded = np.zeros(raw_f.shape, dtype=np.int32)
    table: dict[int, str] = {}
    for idx, value in enumerate(np.unique(raw_f[valid]), start=1):
        encoded[valid & (raw_f == value)] = idx
        table[idx] = zone_key(value)
    return encoded, table


@dataclass(frozen=True)
class GeologyGrid:
    """The classes of a geology map on a raster: `encoded` int32 (0 is none) and its table."""

    encoded: np.ndarray
    encoded_to_zone: dict[int, str]
    transform: tuple[float, float, float, float, float, float]
    crs: str | None
    source_kind: str
    code_field: str


def geology_grid(loaded: GeologyLoaded, support: Raster | None = None) -> GeologyGrid:
    """Encode a loaded map. A vector map is rasterised on `support`, a raster keeps its grid."""
    if loaded.rasters:
        raster = loaded.rasters[0]
        encoded, table = encode_classes(raster.values, raster.nodata)
        grid = GeologyGrid(
            encoded, table, raster.transform, raster.crs, "raster", loaded.code_field
        )
    else:
        if support is None:
            raise DataError(
                "a vector geology map is rasterised on the DEM grid of the domain, and none was "
                "given. Load the DEM first",
                code="E201",
            )
        from affine import Affine
        from rasterio.features import rasterize

        gdf = loaded.features
        if gdf.crs is not None and support.crs is not None and gdf.crs != support.crs:
            gdf = gdf.to_crs(support.crs)
        gdf = gdf[~gdf.geometry.is_empty & gdf.geometry.notna()]
        if gdf.empty:
            raise DataError("the geology map has only empty geometries. Check the map", code="E201")
        zone_to_class: dict[str, int] = {}
        shapes = []
        for geom, raw in zip(gdf.geometry, gdf[loaded.code_field], strict=False):
            key = zone_key(raw)
            if key == "":
                continue
            shapes.append((geom, zone_to_class.setdefault(key, len(zone_to_class) + 1)))
        if not shapes:
            raise DataError("no geology feature has a usable code. Check code_field", code="E201")
        encoded = rasterize(
            shapes=shapes,
            out_shape=support.values.shape,
            transform=Affine(*support.transform),
            fill=0,
            all_touched=False,
            dtype="int32",
        )
        table = {v: k for k, v in zone_to_class.items()}
        grid = GeologyGrid(
            encoded, table, support.transform, support.crs, "vector", loaded.code_field
        )
    if not grid.encoded_to_zone:
        raise DataError(
            "the geology map produced no zone code. Check the map and its code", code="E201"
        )
    return grid


SOURCES = {
    "geology_file": geology_file,
    "geology_url": url_source("geology", read_file),
    "geology_brgm_1m": geology_brgm_1m,
    "geology_brgm_50k": geology_brgm_50k,
}
SECTIONS = {"geology": GeologyData}
