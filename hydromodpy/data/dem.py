"""DEM sources, [data.dem]: a user file, a URL, the IGN BD ALTI 25 m and the IGN RGE ALTI.

A source returns the DEM as a `Raster` (no-data as NaN) with its state (`raw` is conditioned
by the terrain chain) and the sha256 of its file. The IGN sources work in `data/dem/`:
archives in `raw_ign/`, their extraction in `extracted_ign/`, the assembled GeoTIFF in
`processed/` named by a hash of the box. A cached answer needs no host.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from hydromodpy.call import Call
from hydromodpy.errors import ConfigError, DataError
from hydromodpy.io import sha256_file
from hydromodpy.terrain.dem import Raster, read_dem

from . import cache, france, http
from .lock import key_of, locked_of, reject_frozen
from .rasters import cached_row, declared_crs, first_file
from .source import Loaded, Request, UrlOptions, source, url_source

IGN_LICENSE = "etalab-2.0"
"""The SPDX licence the IGN services state, declared at their sources."""

RGE_ALTI_RESOLUTIONS_M = (1.0, 5.0)
RGE_ALTI_DEFAULT_RESOLUTION_M = 5.0
RGE_ALTI_MAX_PIXELS = 150_000_000
"""Largest raster a request assembles: 600 MB as float32. A 1 m box is limited to about 12 km."""
RGE_ALTI_WMS_LAYER = "ELEVATION.ELEVATIONGRIDCOVERAGE.HIGHRES"
RGE_ALTI_WATER_M = -5.0
RGE_ALTI_BLEND_REACH_PX = 3
RGE_ALTI_PROCESSING_VERSION = "water-nodata-blend-1"
"""The mask rule of `mask_rge_alti`, written in the sidecar. A raster masked by another rule
is built again, so change it with the rule."""
RGE_ALTI_BORDER_BUFFER_M = 1000.0
"""The department outlines are buffered by this before a pixel outside them is foreign."""
RGE_ALTI_FOREIGN_WARN_SHARE = 0.01
"""Share of valid pixels outside France above which the RGE ALTI answer carries a warning."""
WMS_URL = "https://data.geopf.fr/wms-r/wms"
WMS_TILE_PX = 2500
GEOPF = "https://data.geopf.fr/telechargement"
_MASK_HALO_PX = RGE_ALTI_BLEND_REACH_PX + 1
_STRIP_ROWS = 1024
_NODATA = -9999.0

# The static index of the BD ALTI 25 m ASC department archives, code to date.
_BDALTI_MAINLAND = (
    "001:2023-08-08 002:2020-09-04 003:2023-08-10 004:2023-08-08 005:2021-08-04 006:2023-08-08 "
    "007:2022-12-16 008:2019-10-14 009:2023-10-04 010:2021-11-04 011:2023-10-04 012:2022-09-29 "
    "013:2022-12-16 014:2022-12-21 015:2022-09-29 016:2023-07-28 017:2023-07-28 018:2023-01-03 "
    "019:2019-12-10 021:2023-01-03 022:2022-10-14 023:2019-11-20 024:2019-10-17 025:2021-01-13 "
    "026:2022-12-16 027:2022-12-21 028:2020-01-22 029:2022-10-14 030:2022-12-16 031:2021-05-12 "
    "032:2021-02-11 033:2021-05-11 034:2022-12-16 035:2022-12-15 036:2022-09-28 037:2023-07-20 "
    "038:2020-11-13 039:2023-08-08 040:2021-04-19 041:2020-01-22 042:2023-08-10 043:2022-10-03 "
    "044:2022-12-20 045:2023-01-03 046:2019-12-10 047:2019-11-21 048:2022-12-16 049:2023-07-20 "
    "050:2022-12-21 051:2020-09-04 052:2021-01-13 053:2023-01-12 054:2021-11-02 055:2019-10-17 "
    "056:2022-12-15 057:2021-11-02 058:2023-08-10 059:2021-09-20 060:2020-09-04 061:2023-01-12 "
    "062:2021-09-20 063:2021-01-22 064:2021-04-19 065:2020-02-11 066:2023-10-04 067:2021-11-02 "
    "068:2021-11-02 069:2023-08-10 070:2021-01-13 071:2023-01-03 072:2023-01-12 073:2020-10-15 "
    "074:2020-10-15 075:2020-07-30 076:2020-10-20 077:2021-03-03 078:2020-07-30 079:2023-07-20 "
    "080:2020-09-04 081:2022-07-29 082:2021-02-11 083:2022-12-05 084:2022-12-16 085:2023-08-11 "
    "086:2023-07-20 087:2021-10-26 088:2021-11-02 089:2023-01-03 090:2021-01-13 091:2021-03-03 "
    "092:2021-03-03 093:2020-07-30 094:2021-03-03 095:2020-07-30"
)
_BDALTI_OTHER = (
    ("02A", "LAMB93-IGN78C", "2020-04-16"),
    ("02B", "LAMB93-IGN78C", "2020-04-16"),
    ("971", "WGS84UTM20-GUAD88", "2014-01-15"),
    ("972", "WGS84UTM20-MART87", "2015-10-21"),
    ("973", "RGFG95UTM22-GUYA77", "2023-08-02"),
    ("974", "RGR92UTM40S-REUN89", "2023-09-05"),
    ("975", "RGSPM06U21-STPM50", "2017-03-27"),
    ("976", "RGM04UTM38S-MAYO53", "2013-12-19"),
    ("977", "WGS84UTM20-GUAD88SB", "2019-11-25"),
    ("978", "WGS84UTM20-GUAD88SM", "2019-11-20"),
)


def bdalti_archives() -> dict[str, str]:
    """Department code to archive name (no `.7z`) of the static BD ALTI 25 m ASC index."""
    names = {
        code: f"BDALTIV2_2-0_25M_ASC_LAMB93-IGN69_D{code}_{date}"
        for code, date in (w.split(":") for w in _BDALTI_MAINLAND.split())
    }
    for code, crs, date in _BDALTI_OTHER:
        names[code] = f"BDALTIV2_2-0_25M_ASC_{crs}_D{code}_{date}"
    return names


class _Base(BaseModel):
    """What every DEM source entry reads: the mask, the extent and the cache refresh."""

    model_config = ConfigDict(extra="forbid")

    mask_path: Path | None = Field(None, description="Mask polygon file asked over.")
    extent: Literal["watershed", "study_area"] | None = Field(
        None, description="Ask over the project extent."
    )
    force_refresh: bool = Field(False, description="Download again instead of reading the cache.")


State = Literal["raw", "conditioned"]
_STATE = "Whether the DEM drains already. `raw` is conditioned by the terrain chain."


class DemFile(_Base):
    """A DEM file of the user, read where it lies."""

    source: Literal["file"] = "file"
    path: Path = Field(
        description="DEM file or folder. Relative: project folder, workspace:<name> reads data/dem/<name>."
    )
    state: State = Field("raw", description=_STATE)


class DemUrl(UrlOptions, _Base):
    """A DEM file at a URL, downloaded once into the data cache."""

    source: Literal["url"] = "url"
    state: State = Field("raw", description=_STATE)


class DemBdAlti(_Base):
    """The IGN BD ALTI at 25 m, from the department archives of the Geoplateforme."""

    source: Literal["bdalti"] = "bdalti"
    departments: list[str] = Field(
        default_factory=list,
        description="Department codes (35, 2A). Else those of regions, else those the box meets.",
    )
    country: str = Field("FR", description="Country code of the administrative selectors.")
    regions: list[str] = Field(default_factory=list, description="French regions, as labels.")
    file_format: str = Field("ASC", description="Archive format asked from the Geoplateforme.")
    crs: str | None = Field(
        None,
        description="CRS filter of the Geoplateforme discovery. A spelling the service does not "
        "know matches nothing, and the static index is used.",
    )

    @model_validator(mode="after")
    def _regions(self) -> DemBdAlti:
        if self.country.upper() == "FR" and self.regions:
            try:
                labels = france.validate_regions(self.regions)
            except ConfigError as error:
                raise ValueError(error.message) from error
            object.__setattr__(self, "regions", labels)
        return self


class DemRgeAlti(_Base):
    """The IGN RGE ALTI at 1 m or 5 m, drawn tile by tile from the Geoplateforme WMS-Raster."""

    source: Literal["rgealti"] = "rgealti"
    resolution_m: float | None = Field(
        None, description="Pixel size in metres: 1 or 5. 5 when unset."
    )

    @model_validator(mode="after")
    def _resolution(self) -> DemRgeAlti:
        if self.resolution_m not in (None, *RGE_ALTI_RESOLUTIONS_M):
            raise ValueError("source 'rgealti' is served at 1 m or 5 m only.")
        return self


RETIRED_SOURCES = {
    "ign_geoplateforme_dem": (
        'source = "ign_geoplateforme_dem" is not accepted any more. Write source = "bdalti" for '
        'the 25 m BD ALTI, or source = "rgealti" with resolution_m = 5 or 1 for the RGE ALTI, '
        "and delete dataset."
    ),
}


class DemData(BaseModel):
    """[data.dem]: the sources of the DEM, tried in order."""

    model_config = ConfigDict(extra="forbid")
    sources: list[
        Annotated[DemFile | DemUrl | DemBdAlti | DemRgeAlti, Field(discriminator="source")]
    ] = Field(min_length=1, description="At least one DEM source.")

    @field_validator("sources", mode="before")
    @classmethod
    def _retired(cls, value: Any) -> Any:
        for row in value if isinstance(value, list) else ():
            tag = row.get("source") if isinstance(row, Mapping) else None
            if isinstance(tag, str) and tag in RETIRED_SOURCES:
                raise ValueError(RETIRED_SOURCES[tag])
        return value


@dataclass(frozen=True)
class DemLoaded(Loaded):
    """A loaded DEM: one raster, its conditioning state and the digest of its file."""

    state: str = "raw"
    sha256: str | None = None


def _read_raster(path: Path) -> Raster:
    """The DEM of one file as a `Raster`, no-data as NaN, refused when it declares no CRS."""
    import rasterio

    if path.suffix.lower() not in (".tif", ".tiff", ".asc"):
        raise DataError(
            f"unsupported DEM format {path.suffix!r} of {path}. "
            "Use a GeoTIFF (.tif, .tiff) or an ESRI ASCII grid (.asc)",
            code="E201",
        )
    with rasterio.open(path) as src:
        declared_crs(src.crs, path, "dem")
    try:
        values, transform, crs, nodata = read_dem(path)
    except ValueError as error:
        raise DataError(f"{error}. Fix the DEM file", code="E201") from error
    return Raster(values, transform, crs, nodata)


def _loaded(path: Path, state: str, warnings: tuple[str, ...] = ()) -> DemLoaded:
    """The `DemLoaded` of one processed or user file, with its warnings."""
    return DemLoaded(
        variable="dem",
        rasters=(_read_raster(path),),
        files=(path,),
        warnings=warnings,
        state=state,
        sha256=sha256_file(path),
    )


def read_file(spec: Any, request: Request, call: Call) -> DemLoaded:
    """The DEM of `spec.path`, where it lies. A folder gives its first DEM file."""
    path = Path(spec.path)
    if not path.exists():
        raise DataError(f"[data.dem] file source path not found: {path}. Check 'path'", code="E200")
    if path.is_dir():
        path = first_file(path, (".tif", ".tiff", ".asc"), "dem")
    return _loaded(path.resolve(), spec.state)


dem_file = source("dem", "file", kind="files")(read_file)


def request_hash(bbox: Sequence[float], departments: Sequence[str] = ()) -> str:
    """The 8 characters that name a processed raster: the box (2 decimals) and the departments."""
    part = "" if not departments else "_" + "_".join(sorted(departments))
    text = f"{bbox[0]:.2f}_{bbox[1]:.2f}_{bbox[2]:.2f}_{bbox[3]:.2f}{part}"
    return hashlib.md5(text.encode()).hexdigest()[:8]


def _part(path: Path) -> Path:
    """The temporary name a file is written under before its rename."""
    return path.with_name(f".{path.name}.{os.getpid()}.part")


def _ign_hit(
    call: Call, spec: Any, folder: Path, name: str, bbox, stem: str, version: str | None = None
) -> tuple[Path, cache.Row | None]:
    """The processed raster of an IGN source and its cache row, None when it is to be built."""
    processed = folder / "processed"
    processed.mkdir(parents=True, exist_ok=True)
    tif = processed / stem
    row = cached_row(call, "dem", name, bbox, refresh=spec.force_refresh)
    if row is not None and row.path.name == stem and row.product_version == version:
        return tif, row
    reject_frozen(locked_of(call), f"forbids a download: {key_of('dem', name, None)} is not cached")
    return tif, None


def _record(tif: Path, name: str, bbox, call: Call, source_unit: str, **provenance: Any) -> None:
    """The sidecar of a processed raster just built."""
    cache.record(
        call.data_root,
        tif,
        variable="dem",
        source=name,
        bbox=bbox,
        crs="EPSG:2154",
        source_unit=source_unit,
        license=IGN_LICENSE,
        fetched_at=datetime.now(UTC),
        locked=locked_of(call),
        **provenance,
    )


def bdalti_departments(spec: DemBdAlti, bbox) -> list[str]:
    """The department codes the BD ALTI is asked for: `departments`, else those of the French
    `regions`, else those the box (EPSG:2154) meets."""
    if spec.departments:
        return sorted({france.department_code(d) for d in spec.departments})
    if spec.regions and spec.country.upper() == "FR":
        return france.departments_in_regions(spec.regions)
    return france.departments_in_bbox(bbox)


def _discover_archive(call: Call, code: str, spec: DemBdAlti) -> str | None:
    """The BD ALTI 25 m ASC archive the Geoplateforme serves for department `code`, or None.

    The service is asked with `zone`, `format` and `crs` as its discovery filters, the way the
    Geoplateforme takes them. None means it does not answer, and the caller falls back to the
    static index: a newer edition is found only when the service answers. A frozen run never
    asks the live service.
    """
    import xml.etree.ElementTree as ET

    if locked_of(call) is not None:
        return None
    params: dict[str, str] = {
        "zone": f"D{code}",
        "format": spec.file_format.upper(),
        "limit": "50",
    }
    if spec.crs:
        params["crs"] = spec.crs
    try:
        response = http.get(call, f"{GEOPF}/resource/BDALTI", params, timeout=30.0)
        if response.status_code >= 400:
            return None
        root = ET.fromstring(response.text)
    except (DataError, ET.ParseError):
        return None  # the service does not answer: the static index below is the fallback
    for entry in root.iter():
        if entry.tag.rsplit("}", 1)[-1] != "entry":
            continue
        title = next(
            (
                child.text.strip()
                for child in entry
                if child.tag.rsplit("}", 1)[-1] == "title" and child.text
            ),
            "",
        )
        if title.startswith("BDALTIV2_2-0_25M_ASC") and f"_D{code}_" in title:
            return title
    return None


def _archives_of(call: Call, spec: DemBdAlti, codes: Sequence[str], raw: Path) -> list[Path]:
    """The archive of each department, discovered at the Geoplateforme, else from the static index."""
    from filelock import FileLock

    index = bdalti_archives()
    paths: list[Path] = []
    for code in codes:
        folder = raw / "bd-alti" / "25m" / f"D{code}"
        folder.mkdir(parents=True, exist_ok=True)
        planned = _discover_archive(call, code, spec) or index.get(code)
        target = folder / f"{planned}.7z" if planned else None
        if (
            not spec.force_refresh
            and target is not None
            and target.is_file()
            and target.stat().st_size
        ):
            paths.append(target)
            continue
        reject_frozen(
            locked_of(call),
            f"forbids a download: {key_of('dem', 'bdalti', None)} needs the archive of "
            f"department {code}, which is not in the data cache",
        )
        if not planned:
            raise DataError(f"no IGN DEM archive found for department {code}", code="E204")
        with FileLock(f"{target}.lock"):
            if spec.force_refresh or not (target.is_file() and target.stat().st_size):
                http.download(call, f"{GEOPF}/download/BDALTI/{planned}/{planned}.7z", target)
        paths.append(target)
    return paths


def _extract(archive: Path, extracted: Path, force: bool) -> list[Path]:
    """The ASC files of one archive, extracted once under `extracted`."""
    from filelock import FileLock

    dest = (
        extracted / f"{archive.parent.name}_{hashlib.sha1(archive.stem.encode()).hexdigest()[:8]}"
    )
    with FileLock(f"{dest}.lock"):
        if force and dest.exists():
            shutil.rmtree(dest)
        if not (dest / ".extracted").exists():
            with tempfile.TemporaryDirectory(prefix=f"ign_dem_{dest.name}_", dir=extracted) as t:
                out = Path(t)
                out.mkdir(parents=True, exist_ok=True)
                try:
                    subprocess.run(
                        ["7z", "x", str(archive), f"-o{out}", "-y"], check=True, capture_output=True
                    )
                except (FileNotFoundError, subprocess.CalledProcessError):
                    try:
                        import py7zr  # no system 7z
                    except ImportError as error:
                        raise DataError(
                            f"no 7z extractor on this machine to read {archive.name}. "
                            "Install p7zip (the 7z command) or py7zr",
                            code="E202",
                        ) from error
                    with py7zr.SevenZipFile(str(archive), mode="r") as z:
                        z.extractall(path=str(out))
                asc = sorted(out.rglob("*.asc"))
                if dest.exists():
                    shutil.rmtree(dest)
                dest.parent.mkdir(parents=True, exist_ok=True)
                if asc:
                    shutil.move(
                        str(Path(os.path.commonpath([str(q.parent) for q in asc]))), str(dest)
                    )
                elif (out / archive.stem).exists():
                    shutil.move(str(out / archive.stem), str(dest))
                else:
                    dest.mkdir(parents=True, exist_ok=True)
                    for child in out.iterdir():
                        shutil.move(str(child), str(dest / child.name))
            (dest / ".extracted").touch()
        return sorted(dest.rglob("*.asc"))


def _mask_sea(mosaic: np.ndarray) -> np.ndarray:
    """BD ALTI writes the sea as 0 m: a zero region that touches the edge or no-data is sea."""
    from scipy import ndimage

    for band in mosaic:
        zero = band == 0.0
        if not zero.any():
            continue
        seed = ndimage.binary_dilation(band == _NODATA)
        seed[0, :] = seed[-1, :] = seed[:, 0] = seed[:, -1] = True
        labels, _ = ndimage.label(zero)
        sea = np.unique(labels[seed & zero])
        band[np.isin(labels, sea[sea > 0])] = _NODATA
    return mosaic


@source("dem", "bdalti", period="refused", selectors=("extent",), license=IGN_LICENSE)
def dem_bdalti(spec: DemBdAlti, request: Request, call: Call) -> DemLoaded:
    """The BD ALTI 25 m over the box: department archives, extracted, merged, sea masked."""
    import rasterio
    from rasterio.merge import merge

    if spec.file_format.upper() != "ASC":
        raise DataError(
            "BD ALTI assembly supports only file_format = 'ASC' at 25 m. Use 'ASC'", code="E208"
        )
    bbox = france.bbox_2154(request.bbox, request.crs)
    codes = bdalti_departments(spec, bbox)
    if not codes:
        raise DataError(
            f"no French department meets the box {tuple(round(v) for v in bbox)}. "
            "The BD ALTI covers France only",
            code="E207",
        )
    tif, row = _ign_hit(
        call,
        spec,
        request.folder,
        "bdalti",
        bbox,
        f"dem_ign_geoplateforme_bdalti_25m_{request_hash(bbox, codes)}.tif",
    )
    if row is not None:
        return _loaded(tif, "raw")
    folder = request.folder
    asc_files: list[Path] = []
    archives = _archives_of(call, spec, codes, folder / "raw_ign")
    for archive in archives:
        asc_files.extend(_extract(archive, folder / "extracted_ign", spec.force_refresh))
    if not asc_files:
        raise DataError(f"no ASC file found in the archives of departments {codes}", code="E204")
    handles = [rasterio.open(str(p)) for p in asc_files]
    try:
        mosaic, transform = merge(handles, bounds=bbox)
    finally:
        for h in handles:
            h.close()
    if not np.issubdtype(mosaic.dtype, np.floating):
        mosaic = mosaic.astype("float32")
    mosaic[mosaic <= -9990.0] = _NODATA
    mosaic = _mask_sea(mosaic)
    profile = {
        "driver": "GTiff",
        "height": mosaic.shape[1],
        "width": mosaic.shape[2],
        "count": mosaic.shape[0],
        "transform": transform,
        "crs": "EPSG:2154",
        "dtype": mosaic.dtype,
        "compress": "deflate",
        "nodata": -9999,
    }
    part = _part(tif)
    with rasterio.open(str(part), "w", **profile) as dst:
        dst.write(mosaic)
    os.replace(part, tif)
    used = {"departments": codes, "archives": [a.name for a in archives]}
    _record(tif, "bdalti", bbox, call, "bd-alti:25m:ASC", fetch_metadata=used)
    return _loaded(tif, "raw")


def _snap(bbox: Sequence[float], res: float) -> tuple[float, float, float, float]:
    """The box grown outward to whole pixels of `res` metres."""
    import math

    x0, y0, x1, y1 = (float(v) for v in bbox)
    return (
        math.floor(x0 / res) * res,
        math.floor(y0 / res) * res,
        math.ceil(x1 / res) * res,
        math.ceil(y1 / res) * res,
    )


def _tiles(snapped: Sequence[float], res: float, px: int = WMS_TILE_PX):
    """The WMS tiles of the snapped box as `(col0, row0, width, height, box)` in EPSG:2154."""
    rows, cols = round((snapped[3] - snapped[1]) / res), round((snapped[2] - snapped[0]) / res)
    for r0 in range(0, rows, px):
        h = min(px, rows - r0)
        for c0 in range(0, cols, px):
            w = min(px, cols - c0)
            x0, y1 = snapped[0] + c0 * res, snapped[3] - r0 * res
            yield c0, r0, w, h, (x0, y1 - h * res, x0 + w * res, y1)


def _fetch_tile(call: Call, tile: tuple) -> np.ndarray:
    """One WMS tile as float32, no-data (-99999 and the blend below -9990) as NaN."""
    from rasterio.errors import RasterioIOError
    from rasterio.io import MemoryFile

    _, _, width, height, box = tile
    params = {
        "SERVICE": "WMS",
        "VERSION": "1.3.0",
        "REQUEST": "GetMap",
        "LAYERS": RGE_ALTI_WMS_LAYER,
        "STYLES": "",
        "CRS": "EPSG:2154",
        "BBOX": ",".join(repr(float(v)) for v in box),
        "WIDTH": width,
        "HEIGHT": height,
        "FORMAT": "image/geotiff",
    }
    reason = ""
    for _ in range(2):
        resp = http.get(call, WMS_URL, params)
        if resp.status_code >= 400:
            raise DataError(f"Geoplateforme WMS request failed ({resp.status_code})", code="E204")
        body = resp.content
        if not body.startswith((b"II*\x00", b"MM\x00*")):
            raise DataError(
                f"WMS-Raster did not answer a GeoTIFF for {box}: {body[:200]!r}", code="E204"
            )
        try:
            with MemoryFile(body) as mem, mem.open() as src:
                if (
                    (src.width, src.height) != (width, height)
                    or abs(src.transform.c - box[0]) > 1e-6
                    or abs(src.transform.f - box[3]) > 1e-6
                ):
                    raise DataError(
                        f"WMS-Raster answered a grid of {src.width}x{src.height} at another origin than {box}",
                        code="E204",
                    )
                data = src.read(1).astype("float32")
        except RasterioIOError as error:
            reason = str(error)
            continue
        data[(data <= -9990.0) | ~np.isfinite(data)] = np.nan
        return data
    raise DataError(
        f"WMS-Raster answered a GeoTIFF that cannot be read for {box}: {reason}", code="E204"
    )


def mask_rge_alti(data: np.ndarray) -> np.ndarray:
    """NaN on no-data, the flat water plateau (-5 m) and the blend of no-data next to them."""
    from scipy import ndimage

    values = np.asarray(data, dtype="float32")
    ones = np.ones((3, 3), dtype=bool)
    with np.errstate(invalid="ignore"):
        seed = np.isnan(values) | (np.abs(values - RGE_ALTI_WATER_M) < 0.005)
        near = ndimage.binary_dilation(seed, structure=ones, iterations=RGE_ALTI_BLEND_REACH_PX)
        blend = near & (values < RGE_ALTI_WATER_M - 0.01)
    rim = ndimage.binary_dilation(blend, structure=ones)
    masked = values.copy()
    masked[seed | blend | rim] = np.nan
    return masked


def _mask_by_strips(raw, dst, snapped, res: float, outline=None) -> tuple[int, int]:
    """Mask `raw` into `dst` by strips of rows, with a halo. Counts the valid and foreign pixels.

    A pixel is foreign when it is valid and outside `outline`, the French department outlines
    buffered by `RGE_ALTI_BORDER_BUFFER_M`: there the WMS serves another source, and the pixels
    are kept as the server answered them.
    """
    from rasterio.features import rasterize
    from rasterio.transform import from_origin
    from rasterio.windows import Window

    rows, cols = raw.height, raw.width
    valid_n = 0
    foreign_n = 0
    for r0 in range(0, rows, _STRIP_ROWS):
        r1 = min(rows, r0 + _STRIP_ROWS)
        first, last = max(0, r0 - _MASK_HALO_PX), min(rows, r1 + _MASK_HALO_PX)
        block = raw.read(1, window=Window(0, first, cols, last - first))
        block[block <= -9990.0] = np.nan
        core = mask_rge_alti(block)[r0 - first : r1 - first]
        valid = np.isfinite(core)
        dst.write(
            np.where(valid, core, _NODATA).astype("float32"), 1, window=Window(0, r0, cols, r1 - r0)
        )
        valid_n += int(valid.sum())
        if outline is not None:
            inside = rasterize(
                [(outline, 1)],
                out_shape=core.shape,
                transform=from_origin(snapped[0], snapped[3] - r0 * res, res, res),
                fill=0,
                dtype="uint8",
            ).astype(bool)
            foreign_n += int((valid & ~inside).sum())
    return valid_n, foreign_n


def foreign_warning(bbox, valid_n: int, foreign_n: int) -> str | None:
    """The warning when more than `RGE_ALTI_FOREIGN_WARN_SHARE` of the valid pixels lie outside
    the French department outlines, where the RGE ALTI layer serves another source."""
    if not valid_n or foreign_n / valid_n <= RGE_ALTI_FOREIGN_WARN_SHARE:
        return None
    return (
        f"RGE ALTI box {tuple(round(v) for v in bbox)}: {100.0 * foreign_n / valid_n:.1f} % of the "
        f"valid pixels lie outside the French department outlines buffered by "
        f"{RGE_ALTI_BORDER_BUFFER_M:.0f} m, where the layer serves another source. "
        "They are kept as the server answered"
    )


def _rge_warnings(bbox, drawn: Mapping[str, Any]) -> tuple[str, ...]:
    """The warnings of an RGE ALTI raster, from the pixel counts its sidecar keeps."""
    warning = foreign_warning(bbox, drawn["valid_pixels"], drawn["outside_france_pixels"])
    return () if warning is None else (warning,)


@source("dem", "rgealti", period="refused", selectors=("extent",), license=IGN_LICENSE)
def dem_rgealti(spec: DemRgeAlti, request: Request, call: Call) -> DemLoaded:
    """The RGE ALTI over the box, from WMS tiles. The box grows outward to whole pixels."""
    import rasterio
    from rasterio.transform import from_origin
    from rasterio.windows import Window

    bbox = france.bbox_2154(request.bbox, request.crs)
    res = RGE_ALTI_DEFAULT_RESOLUTION_M if spec.resolution_m is None else float(spec.resolution_m)
    snapped = _snap(bbox, res)
    rows, cols = round((snapped[3] - snapped[1]) / res), round((snapped[2] - snapped[0]) / res)
    if rows <= 0 or cols <= 0:
        raise DataError(f"empty RGE ALTI request: box {bbox}", code="E207")
    if rows * cols > RGE_ALTI_MAX_PIXELS:
        advice = " or use resolution_m = 5" if res == 1.0 else ""
        raise DataError(
            f"RGE ALTI request of {cols} x {rows} pixels ({rows * cols / 1e6:.0f} million) at "
            f"{res:g} m is above the limit of {RGE_ALTI_MAX_PIXELS / 1e6:.0f} million pixels. "
            f"Reduce the extent{advice}",
            code="E207",
        )
    if not france.departments_in_bbox(bbox):
        raise DataError(
            f"no French department meets the box {tuple(round(v) for v in bbox)}. "
            "The RGE ALTI covers France only",
            code="E207",
        )
    departments = france.departments_in_bbox(
        (
            snapped[0] - RGE_ALTI_BORDER_BUFFER_M,
            snapped[1] - RGE_ALTI_BORDER_BUFFER_M,
            snapped[2] + RGE_ALTI_BORDER_BUFFER_M,
            snapped[3] + RGE_ALTI_BORDER_BUFFER_M,
        )
    )
    from shapely.geometry import box as _box

    outline = france.department_geometry(departments).buffer(RGE_ALTI_BORDER_BUFFER_M)
    outline = outline.intersection(_box(*snapped))
    if outline.is_empty:
        outline = None
    label = f"{int(res)}m" if res.is_integer() else f"{str(res).replace('.', '_')}m"
    tif, row = _ign_hit(
        call,
        spec,
        request.folder,
        "rgealti",
        bbox,
        f"dem_ign_geoplateforme_rgealti_{label}_{request_hash(bbox)}.tif",
        RGE_ALTI_PROCESSING_VERSION,
    )
    if row is not None:
        return _loaded(tif, "raw", _rge_warnings(bbox, row.fetch_metadata))
    profile = {
        "driver": "GTiff",
        "height": rows,
        "width": cols,
        "count": 1,
        "transform": from_origin(snapped[0], snapped[3], res, res),
        "crs": "EPSG:2154",
        "dtype": "float32",
        "nodata": -9999,
        "compress": "deflate",
        "predictor": 3,
        "tiled": True,
        "blockxsize": 256,
        "blockysize": 256,
    }
    with tempfile.TemporaryDirectory(prefix=".rge_raw_", dir=tif.parent) as scratch:
        raw_path = Path(scratch) / "raw.tif"
        with rasterio.open(str(raw_path), "w", **profile) as raw:
            for tile in _tiles(snapped, res):
                data = _fetch_tile(call, tile)
                raw.write(
                    np.where(np.isfinite(data), data, _NODATA).astype("float32"),
                    1,
                    window=Window(tile[0], tile[1], tile[2], tile[3]),
                )
        part = _part(tif)
        with rasterio.open(str(raw_path)) as raw, rasterio.open(str(part), "w", **profile) as dst:
            valid_n, foreign_n = _mask_by_strips(raw, dst, snapped, res, outline)
        if valid_n == 0:
            part.unlink(missing_ok=True)
            raise DataError(
                f"RGE ALTI holds no elevation over the box {bbox} (sea or no coverage)", code="E204"
            )
        os.replace(part, tif)
    drawn = {
        "layer": RGE_ALTI_WMS_LAYER,
        "url": WMS_URL,
        "snapped_bbox": list(snapped),
        "valid_pixels": valid_n,
        "outside_france_pixels": foreign_n,
        "outside_france_buffer_m": RGE_ALTI_BORDER_BUFFER_M,
    }
    _record(
        tif,
        "rgealti",
        bbox,
        call,
        f"rge-alti:{label}:GEOTIFF",
        product_version=RGE_ALTI_PROCESSING_VERSION,
        fetch_metadata=drawn,
    )
    return _loaded(tif, "raw", _rge_warnings(bbox, drawn))


SOURCES = {
    "dem_file": dem_file,
    "dem_url": url_source("dem", read_file),
    "dem_bdalti": dem_bdalti,
    "dem_rgealti": dem_rgealti,
}
SECTIONS = {"dem": DemData}
