"""DEM sources, [data.dem]: a user file, a URL, the IGN BD ALTI 25 m and the IGN RGE ALTI.

A source returns the DEM as a `Raster` (read as `terrain.dem.read_dem` reads it, no-data as
NaN) with its state, `raw` (the terrain chain conditions it) or `conditioned` (it drains
already), and the sha256 of its file. The two IGN sources work in the cache folder
`data/dem/` as the v2 did: department archives in `raw_ign/`, their extraction in
`extracted_ign/` and the assembled GeoTIFF in `processed/`, named by a hash of the box.

v2: data/variables/dem/{config,custom,variable,resolver}.py and apis/{ign_dem_fr,
geoplateforme_download,geoplateforme_wms,_bdalti_archive_index}.py.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import quote, unquote, urlsplit

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from hydromodpy.call import Call
from hydromodpy.errors import ConfigError, DataError
from hydromodpy.io import sha256_file
from hydromodpy.terrain.dem import Raster, read_dem

from . import cache, france, http
from .lock import locked_of, reject_frozen_download
from .source import LICENCES, Loaded, Request, UrlOptions, source, url_source

BD_ALTI_RESOLUTION_M = 25.0
RGE_ALTI_RESOLUTIONS_M = (1.0, 5.0)
RGE_ALTI_DEFAULT_RESOLUTION_M = 5.0
RGE_ALTI_MAX_PIXELS = 150_000_000
"""Largest raster a request assembles: 600 MB as float32. A 1 m box is limited to about 12 km."""
RGE_ALTI_WMS_LAYER = "ELEVATION.ELEVATIONGRIDCOVERAGE.HIGHRES"
RGE_ALTI_WATER_M = -5.0
RGE_ALTI_BLEND_REACH_PX = 3
RGE_ALTI_PROCESSING_VERSION = "rge_alti_mask_v2"
RGE_ALTI_BORDER_BUFFER_M = 1000.0
RGE_ALTI_FOREIGN_WARN_SHARE = 0.01
WMS_URL = "https://data.geopf.fr/wms-r/wms"
WMS_MAX_IMAGE_PX = 5010
WMS_TILE_PX = 2500
GEOPF = "https://data.geopf.fr/telechargement"
_MASK_HALO_PX = RGE_ALTI_BLEND_REACH_PX + 1
_STRIP_ROWS = 1024
_NODATA = -9999.0

_BDALTI_MAINLAND = (
    "001:2023-08-08 002:2020-09-04 003:2023-08-10 004:2023-08-08 005:2021-08-04 "
    "006:2023-08-08 007:2022-12-16 008:2019-10-14 009:2023-10-04 010:2021-11-04 "
    "011:2023-10-04 012:2022-09-29 013:2022-12-16 014:2022-12-21 015:2022-09-29 "
    "016:2023-07-28 017:2023-07-28 018:2023-01-03 019:2019-12-10 021:2023-01-03 "
    "022:2022-10-14 023:2019-11-20 024:2019-10-17 025:2021-01-13 026:2022-12-16 "
    "027:2022-12-21 028:2020-01-22 029:2022-10-14 030:2022-12-16 031:2021-05-12 "
    "032:2021-02-11 033:2021-05-11 034:2022-12-16 035:2022-12-15 036:2022-09-28 "
    "037:2023-07-20 038:2020-11-13 039:2023-08-08 040:2021-04-19 041:2020-01-22 "
    "042:2023-08-10 043:2022-10-03 044:2022-12-20 045:2023-01-03 046:2019-12-10 "
    "047:2019-11-21 048:2022-12-16 049:2023-07-20 050:2022-12-21 051:2020-09-04 "
    "052:2021-01-13 053:2023-01-12 054:2021-11-02 055:2019-10-17 056:2022-12-15 "
    "057:2021-11-02 058:2023-08-10 059:2021-09-20 060:2020-09-04 061:2023-01-12 "
    "062:2021-09-20 063:2021-01-22 064:2021-04-19 065:2020-02-11 066:2023-10-04 "
    "067:2021-11-02 068:2021-11-02 069:2023-08-10 070:2021-01-13 071:2023-01-03 "
    "072:2023-01-12 073:2020-10-15 074:2020-10-15 075:2020-07-30 076:2020-10-20 "
    "077:2021-03-03 078:2020-07-30 079:2023-07-20 080:2020-09-04 081:2022-07-29 "
    "082:2021-02-11 083:2022-12-05 084:2022-12-16 085:2023-08-11 086:2023-07-20 "
    "087:2021-10-26 088:2021-11-02 089:2023-01-03 090:2021-01-13 091:2021-03-03 "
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


State = Literal["raw", "conditioned"]
_STATE = "Whether the DEM drains already. `raw` is conditioned by the terrain chain."


class DemFile(_Base):
    """A DEM file or a folder holding one (GeoTIFF or Esri ASCII grid)."""

    source: Literal["file"] = "file"
    path: Path = Field(
        description="DEM file or folder. Relative: project folder, workspace:<name> reads data/<variable>/<name>."
    )
    state: State = Field("raw", description=_STATE)


class DemUrl(UrlOptions, _Base):
    """A remote DEM file, pinned by its sha256 when `https` is not used."""

    source: Literal["url"] = "url"
    state: State = Field("raw", description=_STATE)


class DemBdAlti(_Base):
    """The IGN BD ALTI at 25 m, assembled from the department archives of the Geoplateforme."""

    source: Literal["bdalti"] = "bdalti"
    departments: list[str] = Field(
        default_factory=list, description="Department codes to fetch. Else the box gives them."
    )
    country: str = Field("FR", description="Country code of the administrative selectors.")
    regions: list[str] = Field(default_factory=list, description="French regions, as labels.")
    file_format: str = Field("ASC", description="Archive format asked from the Geoplateforme.")
    crs: str | None = Field(None, description="CRS filter of the Geoplateforme discovery.")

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
        None, description="Pixel size in metres, 1 or 5. 5 when unset. Unit: m."
    )

    @model_validator(mode="after")
    def _resolution(self) -> DemRgeAlti:
        if self.resolution_m not in (None, *RGE_ALTI_RESOLUTIONS_M):
            raise ValueError("source 'rgealti' is served at 1 m or 5 m only.")
        return self


RETIRED_SOURCES = {
    "ign_geoplateforme_dem": (
        'source = "ign_geoplateforme_dem" is not accepted any more. Write source = '
        '"bdalti" for the 25 m BD ALTI, or source = "rgealti" with resolution_m = 5 or 1 '
        "for the RGE ALTI, and delete dataset."
    ),
}


class DemData(BaseModel):
    """[data.dem]"""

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
    """A loaded DEM: `rasters[0]`, its state and the sha256 of `files[0]`."""

    state: str = "raw"
    sha256: str | None = None


# -- user file and url ---------------------------------------------------------------------------


def _find_in_folder(folder: Path) -> Path:
    for ext in (".tif", ".tiff", ".asc"):
        found = [p for p in sorted(folder.glob(f"*{ext}")) if p.stem.upper() != "EXAMPLE"]
        if found:
            return found[0]
    raise DataError(
        f"no DEM file (tif, asc) found in {folder}. Point 'path' at the file", code="E200"
    )


def _read_raster(path: Path) -> Raster:
    import rasterio

    if path.suffix.lower() not in (".tif", ".tiff", ".asc"):
        raise DataError(
            f"unsupported DEM format {path.suffix!r} for {path}. Use a .tif, .tiff or .asc file",
            code="E201",
        )
    with rasterio.open(path) as src:
        declared = src.crs
    if declared is None or not str(declared).strip():
        raise DataError(
            f"dem: {path} declares no CRS, and HydroModPy does not guess one. Write the CRS "
            "into the file with 'gdal_edit.py -a_srs EPSG:<code> <file>'",
            code="E201",
        )
    try:
        values, transform, crs, nodata = read_dem(path)
    except ValueError as error:
        raise DataError(f"{error}. Fix the DEM file", code="E201") from error
    return Raster(values, transform, crs, nodata)


def _loaded(path: Path, state: str, warnings: tuple[str, ...] = ()) -> DemLoaded:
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
    path = path if path.is_absolute() else call.data_root / path
    if not path.exists():
        raise DataError(f"[data.dem] file source path not found: {path}. Check 'path'", code="E200")
    if path.is_dir():
        path = _find_in_folder(path)
    return _loaded(path.resolve(), spec.state)


dem_file = source("dem", "file", kind="files")(read_file)


# -- IGN sources: the box, the cache, the archives --------------------------------------------


def _no_host(spec: Any) -> tuple[str, ...]:
    """A cache hit needs no host. `http` checks the host of each real request."""
    return ()


def request_hash(bbox: Sequence[float], departments: Sequence[str] = ()) -> str:
    """The 8 characters that name a processed raster: the box (2 decimals) and the departments."""
    part = "" if not departments else "_" + "_".join(sorted(departments))
    text = f"{bbox[0]:.2f}_{bbox[1]:.2f}_{bbox[2]:.2f}_{bbox[3]:.2f}{part}"
    return hashlib.md5(text.encode()).hexdigest()[:8]


def _cache_request(bbox, departments, dataset, resolution, file_format, version=None) -> dict:
    request: dict[str, Any] = {
        "schema_version": "ign_geoplateforme_dem_processed_v2",
        "dataset": dataset,
        "resolution_m": float(resolution),
        "file_format": file_format.upper(),
        "crs": "EPSG:2154",
        "bbox": [float(v) for v in bbox],
        "departments": list(departments),
    }
    if version is not None:
        request["processing_version"] = version
    return request


def _raster_fits(path: Path, request: Mapping[str, Any]) -> bool:
    import rasterio

    try:
        with rasterio.open(path) as ds:
            if ds.width <= 0 or ds.height <= 0 or str(ds.crs or "") != "EPSG:2154":
                return False
            if ds.nodata != _NODATA:
                return False
            res = float(request["resolution_m"])
            if abs(abs(ds.res[0]) - res) > 1e-6 or abs(abs(ds.res[1]) - res) > 1e-6:
                return False
            x0, y0, x1, y1 = request["bbox"]
            tol = max(abs(ds.res[0]), abs(ds.res[1]), 1.0)
            b = ds.bounds
            return not (
                b.left > x0 + tol or b.bottom > y0 + tol or b.right < x1 - tol or b.top < y1 - tol
            )
    except rasterio.errors.RasterioError:
        return False


def _is_cached(tif: Path, request: dict) -> bool:
    meta = tif.with_suffix(".json")
    if not tif.is_file():
        return False
    if meta.is_file():
        try:
            known = json.loads(meta.read_text(encoding="utf-8")).get("request")
        except (OSError, json.JSONDecodeError):
            return False
        return known == request and _raster_fits(tif, request)
    return _raster_fits(tif, request)


def _write_meta(tif: Path, request: dict, archives: Sequence[Path] = (), wms: Any = None) -> None:
    meta: dict[str, Any] = {
        "request": request,
        "raster": {"path": tif.name, "size_bytes": tif.stat().st_size},
        "archives": [{"path": str(a), "size_bytes": a.stat().st_size} for a in archives],
        "adopted_unversioned_cache": False,
        "created_at_utc": datetime.now(UTC).isoformat(),
    }
    if wms is not None:
        meta["wms"] = dict(wms)
    text = json.dumps(meta, indent=2, ensure_ascii=True, sort_keys=True) + "\n"
    part = tif.with_suffix(".json").with_name(f".{tif.stem}.{os.getpid()}.part")
    part.write_text(text, encoding="utf-8")
    os.replace(part, tif.with_suffix(".json"))


def _staged(path: Path) -> Path:
    return path.with_name(f".{path.name}.{os.getpid()}.part")


def _seal(tif: Path, name: str, bbox, call: Call, state_unit: str, meta: dict) -> DemLoaded:
    """Write the sidecar of the processed raster, as the v2 variable did, and read it."""
    cache.record(
        call.data_root,
        tif,
        variable="dem",
        source=name,
        bbox=bbox,
        crs="EPSG:2154",
        source_unit=state_unit,
        fetch_metadata=meta,
        license=LICENCES.get(name),
        fetched_at=datetime.now(UTC),
        locked=locked_of(call),
    )
    return _loaded(tif, "raw")


# -- Geoplateforme discovery and download -----------------------------------------------------


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _atom(call: Call, url: str, params: dict) -> list[dict]:
    """Every entry of a paged Atom endpoint as `{title, id, links, props}`."""
    entries: list[dict] = []
    page, total = 1, None
    while True:
        resp = http.get(call, url, {**params, "page": page, "limit": 50})
        if resp.status_code >= 400:
            raise DataError(
                f"Geoplateforme request failed ({resp.status_code}) for {url}. Try again later",
                code="E204",
            )
        try:
            root = ET.fromstring(resp.text)
        except ET.ParseError as error:
            raise DataError(
                f"the answer of {url} is not valid Atom XML. Try again later", code="E204"
            ) from error
        found = []
        for el in root.iter():
            name = _local(el.tag)
            if name.lower() == "totalentries" and el.text and el.text.strip().isdigit():
                total = int(el.text)
            if name == "entry":
                row: dict[str, Any] = {"title": "", "id": "", "links": [], "props": {}}
                for child in el:
                    tag, text = _local(child.tag), (child.text or "").strip()
                    if tag in ("title", "id"):
                        row[tag] = text
                    elif tag == "link" and child.attrib.get("href"):
                        row["links"].append(child.attrib["href"])
                    elif text:
                        row["props"][tag] = text
                row["id"] = row["id"] or row["title"]
                found.append(row)
        if not found:
            return entries
        entries.extend(found)
        if total is not None and len(entries) >= total:
            return entries
        page += 1


def _discover(call: Call, department: str, crs: str | None) -> list[tuple[str, str]]:
    """`(file name, url)` of the BD ALTI 25 m ASC archives of a department, or []."""
    params = {"zone": f"D{department}", "format": "ASC", "crs": crs}
    params = {k: v for k, v in params.items() if v}
    found = []
    for sub in _atom(call, f"{GEOPF}/resource/BDALTI", params):
        sub_name = Path(sub["id"].rstrip("/")).name if sub["id"] else sub["title"]
        base = f"{GEOPF}/resource/BDALTI/{quote(sub_name.strip())}"
        for entry in _atom(call, base, params):
            url = next((x for x in entry["links"] if "/telechargement/download/" in x), "")
            name = next(
                (
                    Path(entry["props"][k]).name
                    for k in ("file", "filename", "name")
                    if k in entry["props"]
                ),
                unquote(Path(urlsplit(url).path).name) if url else Path(entry["title"]).name,
            )
            if "ASC" in name.upper() and "25M" in name.upper():
                found.append(
                    (name, url or f"{GEOPF}/download/BDALTI/{quote(sub_name)}/{quote(name)}")
                )
    return found


def _archives_of(call: Call, spec: DemBdAlti, codes: Sequence[str], raw: Path) -> list[Path]:
    """Download the archive of each department that is not on disk yet."""
    from filelock import FileLock

    index = bdalti_archives()
    paths: list[Path] = []
    for code in codes:
        folder = raw / "bd-alti" / "25m" / f"D{code}"
        folder.mkdir(parents=True, exist_ok=True)
        planned = f"{index[code]}.7z" if code in index else None
        target = folder / planned if planned else None
        if (
            not spec.force_refresh
            and target is not None
            and target.is_file()
            and target.stat().st_size
        ):
            paths.append(target)
            continue
        reject_frozen_download(
            locked_of(call),
            variable="dem",
            source="bdalti",
            station_id=None,
            detail=f"needs the archive of department {code}, which is not in the data cache",
        )
        files = []
        try:
            files = _discover(call, code, spec.crs)
        except DataError:
            files = []  # discovery is incomplete at the Geoplateforme: the static index answers
        if not files and planned:
            files = [(planned, f"{GEOPF}/download/BDALTI/{index[code]}/{planned}")]
        if not files:
            raise DataError(f"no IGN DEM archive found for department {code}", code="E204")
        for name, url in files:
            target = folder / name
            with FileLock(f"{target}.lock"):
                if spec.force_refresh or not (target.is_file() and target.stat().st_size):
                    http.download(call, url, target)
            paths.append(target)
    return paths


def _extract_7z(archive: Path, out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    try:
        subprocess.run(["7z", "x", str(archive), f"-o{out}", "-y"], check=True, capture_output=True)
        return
    except (FileNotFoundError, subprocess.CalledProcessError):
        pass  # no system 7z: py7zr below
    try:
        import py7zr
    except ImportError:
        raise DataError(
            "cannot extract a .7z archive. Install p7zip (7z) or the py7zr package", code="E202"
        ) from None
    with py7zr.SevenZipFile(str(archive), mode="r") as z:
        z.extractall(path=str(out))


def _extract_dir(extracted: Path, archive: Path) -> Path:
    department = archive.parent.name
    if not department.upper().startswith("D"):
        department = "DUNK"
    return extracted / f"{department}_{hashlib.sha1(archive.stem.encode()).hexdigest()[:8]}"


def _install(tmp: Path, archive: Path, dest: Path) -> None:
    asc = sorted(tmp.rglob("*.asc"))
    if dest.exists():
        shutil.rmtree(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if asc:
        shutil.move(str(Path(os.path.commonpath([str(p.parent) for p in asc]))), str(dest))
    elif (tmp / archive.stem).exists():
        shutil.move(str(tmp / archive.stem), str(dest))
    else:
        dest.mkdir(parents=True, exist_ok=True)
        for child in tmp.iterdir():
            shutil.move(str(child), str(dest / child.name))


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


@source("dem", "bdalti", hosts=_no_host, period="refused", selectors=("extent",))
def dem_bdalti(spec: DemBdAlti, request: Request, call: Call) -> DemLoaded:
    """The BD ALTI 25 m over the box: department archives, extracted, merged, sea masked."""
    from filelock import FileLock

    if spec.file_format.upper() != "ASC":
        raise DataError(
            "BD ALTI assembly supports only file_format = 'ASC' at 25 m. Use 'ASC'", code="E208"
        )
    bbox = france.bbox_2154(request.bbox, request.crs)
    codes = (
        sorted({france.department_code(d) for d in spec.departments})
        if spec.departments
        else france.departments_in_bbox(bbox)
    )
    if not codes:
        raise DataError(
            f"no department found overlapping the box {bbox}. Give the box in EPSG:2154",
            code="E207",
        )
    folder = request.folder
    processed, raw, extracted = folder / "processed", folder / "raw_ign", folder / "extracted_ign"
    processed.mkdir(parents=True, exist_ok=True)
    tif = processed / f"dem_ign_geoplateforme_bdalti_25m_{request_hash(bbox, codes)}.tif"
    wanted = _cache_request(bbox, codes, "bd-alti", BD_ALTI_RESOLUTION_M, "ASC")
    meta = {
        "provider": "ign_geoplateforme",
        "dataset": "bd-alti",
        "resolution_m": BD_ALTI_RESOLUTION_M,
        "file_format": "ASC",
        "departments": list(spec.departments),
        "regions": list(spec.regions),
    }
    unit = "bd-alti:25m:ASC"
    if not spec.force_refresh and _is_cached(tif, wanted):
        return _seal(tif, "bdalti", bbox, call, unit, meta)
    reject_frozen_download(
        locked_of(call), variable="dem", source="bdalti", station_id=None, detail="is not cached"
    )
    import rasterio
    from rasterio.merge import merge

    archives = _archives_of(call, spec, codes, raw)
    extracted.mkdir(parents=True, exist_ok=True)
    asc_files: list[Path] = []
    for archive in archives:
        dest = _extract_dir(extracted, archive)
        with FileLock(f"{dest}.lock"):
            if spec.force_refresh and dest.exists():
                shutil.rmtree(dest)
            if not (dest / ".extracted").exists():
                with tempfile.TemporaryDirectory(
                    prefix=f"ign_dem_{dest.name}_", dir=extracted
                ) as t:
                    _extract_7z(archive, Path(t))
                    _install(Path(t), archive, dest)
                (dest / ".extracted").touch()
            asc_files.extend(sorted(dest.rglob("*.asc")))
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
    part = _staged(tif)
    with rasterio.open(str(part), "w", **profile) as dst:
        dst.write(mosaic)
    os.replace(part, tif)
    _write_meta(tif, wanted, archives)
    return _seal(tif, "bdalti", bbox, call, unit, meta)


# -- RGE ALTI: WMS tiles ---------------------------------------------------------------------------


def _snap(bbox: Sequence[float], res: float) -> tuple[float, float, float, float]:
    import math

    x0, y0, x1, y1 = (float(v) for v in bbox)
    return (
        math.floor(x0 / res) * res,
        math.floor(y0 / res) * res,
        math.ceil(x1 / res) * res,
        math.ceil(y1 / res) * res,
    )


def _tiles(snapped: Sequence[float], res: float, px: int = WMS_TILE_PX):
    """`(col_off, row_off, width, height, bbox)` of the tiles of a snapped box."""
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
                if (src.width, src.height) != (width, height):
                    raise DataError(
                        f"WMS-Raster answered {src.width}x{src.height} pixels, asked "
                        f"{width}x{height}, for {box}",
                        code="E204",
                    )
                if abs(src.transform.c - box[0]) > 1e-6 or abs(src.transform.f - box[3]) > 1e-6:
                    raise DataError(
                        f"WMS-Raster answered a grid that starts elsewhere than {box}", code="E204"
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


def _mask_by_strips(raw, dst, snapped, res: float, departments: Sequence[str]) -> tuple[int, int]:
    """Mask `raw` into `dst` by strips of rows, with a halo. Counts valid and foreign pixels."""
    from rasterio.features import rasterize
    from rasterio.transform import from_origin
    from rasterio.windows import Window
    from shapely.geometry import box

    rows, cols = raw.height, raw.width
    outline = None
    if departments:
        outline = france.department_geometry(departments).buffer(RGE_ALTI_BORDER_BUFFER_M)
        outline = outline.intersection(box(*snapped))
        outline = None if outline.is_empty else outline
    valid_n = foreign_n = 0
    for r0 in range(0, rows, _STRIP_ROWS):
        r1 = min(rows, r0 + _STRIP_ROWS)
        first, last = max(0, r0 - _MASK_HALO_PX), min(rows, r1 + _MASK_HALO_PX)
        block = raw.read(1, window=Window(0, first, cols, last - first))
        block[block <= -9990.0] = np.nan
        core = mask_rge_alti(block)[r0 - first : r1 - first]
        valid = np.isfinite(core)
        dst.write(
            np.where(valid, core, _NODATA).astype("float32"),
            1,
            window=Window(0, r0, cols, r1 - r0),
        )
        valid_n += int(valid.sum())
        if outline is None:
            foreign_n += int(valid.sum())
            continue
        inside = rasterize(
            [(outline, 1)],
            out_shape=core.shape,
            transform=from_origin(snapped[0], snapped[3] - r0 * res, res, res),
            fill=0,
            dtype="uint8",
        ).astype(bool)
        foreign_n += int((valid & ~inside).sum())
    return valid_n, foreign_n


@source("dem", "rgealti", hosts=_no_host, period="refused", selectors=("extent",))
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
            f"no department found overlapping the box {bbox}. Give the box in EPSG:2154",
            code="E207",
        )
    label = f"{int(res)}m" if res.is_integer() else f"{str(res).replace('.', '_')}m"
    processed = request.folder / "processed"
    processed.mkdir(parents=True, exist_ok=True)
    tif = processed / f"dem_ign_geoplateforme_rgealti_{label}_{request_hash(bbox)}.tif"
    wanted = _cache_request(bbox, [], "rge-alti", res, "GEOTIFF", RGE_ALTI_PROCESSING_VERSION)
    meta = {
        "provider": "ign_geoplateforme",
        "dataset": "rge-alti",
        "resolution_m": res,
        "file_format": "GEOTIFF",
        "departments": [],
        "regions": [],
    }
    unit = f"rge-alti:{label}:GEOTIFF"
    if not spec.force_refresh and _is_cached(tif, wanted):
        return _seal(tif, "rgealti", bbox, call, unit, meta)
    reject_frozen_download(
        locked_of(call), variable="dem", source="rgealti", station_id=None, detail="is not cached"
    )
    tiles = list(_tiles(snapped, res))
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
    with tempfile.TemporaryDirectory(prefix=".rge_raw_", dir=processed) as scratch:
        raw_path = Path(scratch) / "raw.tif"
        with rasterio.open(str(raw_path), "w", **profile) as raw:
            for tile in tiles:
                data = _fetch_tile(call, tile)
                raw.write(
                    np.where(np.isfinite(data), data, _NODATA).astype("float32"),
                    1,
                    window=Window(tile[0], tile[1], tile[2], tile[3]),
                )
        edge = RGE_ALTI_BORDER_BUFFER_M
        departments = france.departments_in_bbox(
            (snapped[0] - edge, snapped[1] - edge, snapped[2] + edge, snapped[3] + edge)
        )
        part = _staged(tif)
        with rasterio.open(str(raw_path)) as raw, rasterio.open(str(part), "w", **profile) as dst:
            valid_n, foreign_n = _mask_by_strips(raw, dst, snapped, res, departments)
        if valid_n == 0:
            part.unlink(missing_ok=True)
            raise DataError(
                f"RGE ALTI holds no elevation over the box {bbox} (sea or no coverage)", code="E204"
            )
        os.replace(part, tif)
    share = foreign_n / valid_n
    warnings = ()
    if share > RGE_ALTI_FOREIGN_WARN_SHARE:
        warnings = (
            f"RGE ALTI box {bbox}: {100 * share:.1f} % of the valid pixels lie outside the French "
            f"department outlines (buffered by {edge:.0f} m), where the layer serves another "
            "source. They are kept as the server answered.",
        )
    _write_meta(
        tif,
        wanted,
        wms={
            "layer": RGE_ALTI_WMS_LAYER,
            "url": WMS_URL,
            "tiles": len(tiles),
            "tile_px": WMS_TILE_PX,
            "snapped_bbox": list(snapped),
            "valid_pixels": valid_n,
            "outside_france_pixels": foreign_n,
            "outside_france_share": share,
            "outside_france_buffer_m": edge,
        },
    )
    loaded = _seal(tif, "rgealti", bbox, call, unit, meta)
    return DemLoaded(**{**loaded.__dict__, "warnings": warnings})


SOURCES = {
    "dem_file": dem_file,
    "dem_url": url_source("dem", read_file),
    "dem_bdalti": dem_bdalti,
    "dem_rgealti": dem_rgealti,
}
SECTIONS = {"dem": DemData}
