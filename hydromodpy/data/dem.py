"""DEM sources, [data.dem]: a user file, a URL, the IGN BD ALTI 25 m and the IGN RGE ALTI.

A source returns the DEM as a `Raster` (no-data as NaN) with its state (`raw` is conditioned
by the terrain chain) and the sha256 of its file. The IGN sources work in `data/dem/`:
archives in `raw_ign/`, their extraction in `extracted_ign/`, the assembled GeoTIFF in
`processed/` named by a hash of the box. A cached answer needs no host.

The RGE ALTI draws the sea and the flat water as -5 m, and the pixels between such water and the
land are a blend of the two. `mask_rge_alti` removes them, after the table [data.dem.water_mask].
The same layer draws another source outside France: the table [data.dem.border] says when a
warning is written about it.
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
from typing import Annotated, Any, ClassVar, Literal

import numpy as np
from pydantic import Field, model_validator

from hydromodpy.call import Call, require_path
from hydromodpy.errors import ConfigError, DataError
from hydromodpy.io import sha256_file
from hydromodpy.options import Numbers, dev, expert, user
from hydromodpy.terrain.dem import Raster, read_dem
from hydromodpy.units import Length

from . import cache, france, http
from .lock import key_of, locked_of, reject_frozen
from .rasters import cached_row, declared_crs, first_file
from .source import (
    CrsOptions,
    DataSection,
    Loaded,
    MaskedOptions,
    RefreshOptions,
    Request,
    UrlOptions,
    _refuse_bounds,
    input_path,
    source,
    url_source,
)

IGN_LICENSE = "etalab-2.0"
"""The SPDX licence the IGN services state, declared at their sources."""

RGE_ALTI_RESOLUTIONS_M = (1.0, 5.0)
RGE_ALTI_DEFAULT_RESOLUTION_M = 5.0
RGE_ALTI_WMS_LAYER = "ELEVATION.ELEVATIONGRIDCOVERAGE.HIGHRES"
RGE_ALTI_WATER_M = -5.0
RGE_ALTI_PROCESSING_VERSION = "water-nodata-blend-1"
"""The mask rule of `mask_rge_alti`, written in the sidecar. A raster masked by another rule
is built again, so change it with the rule. A raster masked with other numbers than the defaults
carries their digest after it."""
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
    """Department code to archive name (no `.7z`) of the static BD ALTI 25 m ASC index.

    Returns
    -------
    dict[str, str]
        Archive name of each department code.
    """
    names = {
        code: f"BDALTIV2_2-0_25M_ASC_LAMB93-IGN69_D{code}_{date}"
        for code, date in (w.split(":") for w in _BDALTI_MAINLAND.split())
    }
    for code, crs, date in _BDALTI_OTHER:
        names[code] = f"BDALTIV2_2-0_25M_ASC_{crs}_D{code}_{date}"
    return names


class WaterMaskNumbers(Numbers):
    """[data.dem.water_mask] which RGE ALTI pixels around flat water are removed."""

    blend_reach: int = dev(
        3,
        ge=1,
        le=50,
        unit="pixels",
        description="Distance from the water or from no-data within which a pixel below the "
        "water level is a blend of the two.",
    )
    rim: int = dev(
        1,
        ge=1,
        le=10,
        unit="pixels",
        description="Width removed around the blended pixels.",
    )
    water_tolerance: Length = dev(
        0.005,
        ge=0,
        description="A pixel this close to -5 m is flat water.",
    )
    blend_depth: Length = dev(
        0.01,
        ge=0,
        description="A pixel near water is a blend when it lies this much below the water level.",
    )


class BorderNumbers(Numbers):
    """[data.dem.border] the RGE ALTI outside France, where the layer draws another source."""

    buffer: Length = dev(
        1000.0,
        ge=0,
        description="The department outlines are widened by this before a pixel outside them "
        "counts as foreign.",
    )
    warning_share: float = dev(
        0.01,
        ge=0,
        le=1,
        unit="-",
        description="A warning is written when more than this share of the pixels is foreign.",
    )


class _Base(MaskedOptions, RefreshOptions):
    """What every DEM source entry reads: the mask and the cache refresh."""


State = Literal["raw", "conditioned"]
_STATE = (
    "Whether the DEM drains already. `raw` is filled and breached by the terrain chain, "
    "`conditioned` is used as it is."
)


class DemFile(_Base):
    """A DEM file of the user, read where it lies."""

    source: Literal["file"] = "file"
    path: Path = Field(
        examples=["data:dem/dem_25m.tif"],
        description="DEM file or folder, relative to the project file, or data:<path>.",
    )
    state: State = Field("raw", description=_STATE)


class DemUrl(UrlOptions, _Base):
    """A DEM file at a URL, downloaded once into the data cache."""

    source: Literal["url"] = "url"
    state: State = Field("raw", description=_STATE)


class DemBdAlti(_Base, CrsOptions):
    """The IGN BD ALTI at 25 m, from the department archives of the Geoplateforme."""

    source: Literal["bdalti"] = "bdalti"
    departments: list[str] = Field(
        default_factory=list,
        examples=[["35", "22"]],
        description="Department codes (35, 2A). Else those of regions, else those the box meets.",
    )
    country: str = expert(
        "FR",
        description="Country code of the administrative names. Only FR has a list of regions.",
    )
    regions: list[str] = Field(
        default_factory=list,
        examples=[["Bretagne"]],
        description="Names of French regions, whose departments are read.",
    )

    @model_validator(mode="after")
    def _regions(self) -> DemBdAlti:
        """With country FR, regions are the names of French regions."""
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
    resolution: Length | None = user(
        None,
        unset="5 m",
        examples=["1 m"],
        description="Pixel size of the RGE ALTI, 1 m or 5 m.",
    )
    largest_raster: int = expert(
        150_000_000,
        ge=1,
        le=1_000_000_000,
        unit="pixels",
        description="A request of more pixels is refused. 150 million pixels take 600 MB, and a "
        "box of about 12 km at 1 m.",
    )
    water_mask: WaterMaskNumbers = dev(
        WaterMaskNumbers(), description="Which pixels around flat water are removed."
    )
    border: BorderNumbers = dev(
        BorderNumbers(), description="When a warning says that pixels lie outside France."
    )

    @model_validator(mode="after")
    def _resolution(self) -> DemRgeAlti:
        """The RGE ALTI is served at 1 m or 5 m only."""
        if self.resolution not in (None, *RGE_ALTI_RESOLUTIONS_M):
            raise ValueError("source 'rgealti' is served at 1 m or 5 m only.")
        return self


RETIRED_SOURCES = {
    "ign_geoplateforme_dem": (
        'source = "ign_geoplateforme_dem" is not accepted any more. Write source = "bdalti" for '
        'the 25 m BD ALTI, or source = "rgealti" with resolution = "5 m" or "1 m" for the RGE ALTI, '
        "and delete dataset."
    ),
}


class DemData(DataSection):
    """[data.dem]: the source of the DEM."""

    variable: ClassVar[str] = "dem"
    retired_sources: ClassVar[Mapping[str, str]] = RETIRED_SOURCES
    sources: list[
        Annotated[DemFile | DemUrl | DemBdAlti | DemRgeAlti, Field(discriminator="source")]
    ] = Field(
        min_length=1,
        max_length=1,
        examples=[[{"source": "bdalti"}]],
        description="The one source of the DEM.",
    )


@dataclass(frozen=True)
class DemLoaded(Loaded):
    """A loaded DEM: one raster, its conditioning state and the digest of its file.

    Parameters
    ----------
    state : str, optional
        `raw`, to be filled and breached by the terrain chain, or `conditioned`, used as it is.
    sha256 : str | None, optional
        SHA-256 digest of the DEM file, None when not computed.
    """

    state: str = "raw"
    sha256: str | None = None


def _read_raster(path: Path) -> Raster:
    """The DEM of one file as a `Raster`, no-data as NaN, refused when it declares no CRS.

    Parameters
    ----------
    path : Path
        GeoTIFF or ESRI ASCII grid. From `data.dem._file_at` or `data.dem._ign_hit`.

    Returns
    -------
    Raster
        DEM in m, no-data as NaN.

    Raises
    ------
    DataError
        When the format, the CRS or the grid is refused.
    """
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
    """The `DemLoaded` of one processed or user file, with its warnings.

    Parameters
    ----------
    path : Path
        DEM file, processed or of the user. From `data.dem._file_at` or `data.dem._ign_hit`.
    state : str
        `raw` or `conditioned`.
    warnings : tuple[str, ...], optional
        Warnings carried by the result. From `data.dem._rge_warnings`.

    Returns
    -------
    DemLoaded
        DEM with its state and digest.
    """
    return DemLoaded(
        variable="dem",
        rasters=(_read_raster(path),),
        files=(path,),
        warnings=warnings,
        state=state,
        sha256=sha256_file(path),
    )


def _file_at(path: Path) -> Path:
    """The DEM file a path names, the first one of a folder. Refused (E200) when it is not there.

    Parameters
    ----------
    path : Path
        DEM file, or folder that holds one.

    Returns
    -------
    Path
        Absolute path of the file.

    Raises
    ------
    DataError
        When the path does not exist.
    """
    if not path.exists():
        raise DataError(f"[data.dem] file source path not found: {path}. Check 'path'", code="E200")
    if path.is_dir():
        path = first_file(path, (".tif", ".tiff", ".asc"), "dem")
    return path.resolve()


def read_file(spec: Any, request: Request, call: Call) -> DemLoaded:
    """The DEM of `spec.path`, where it lies. A folder gives its first DEM file.

    Parameters
    ----------
    spec : Any
        Path and state of the DEM, from `[data.dem]`.
    request : Request
        Request of the source, not used.
    call : Call
        Call of the run, not used.

    Returns
    -------
    DemLoaded
        DEM of the file.
    """
    return _loaded(_file_at(Path(spec.path)), spec.state)


def check_file(spec: DemFile, outlet: tuple[float, float] | None, call: Call) -> None:
    """Refuse a DEM file that is not there (E200) and an outlet outside it (E201).

    Only the header of the file is read, so this is fast on a DEM of any size.

    Parameters
    ----------
    spec : DemFile
        Entry `file` of `[data.dem]`. From `api.verbs.project_of`.
    outlet : tuple[float, float] | None
        Outlet (x, y) in the CRS of the DEM, None to check the file only, from `[site]`.
    call : Call
        Its bounds and roots resolve and check the path. From `ProjectBase.call`.

    Raises
    ------
    DataError
        When the file is missing or the outlet lies outside it.
    """
    import rasterio
    from rasterio.transform import rowcol

    given = input_path(spec.path, "dem", call)
    _refuse_bounds(require_path, call.bounds, given, "dem_file")
    path = _file_at(given)
    if outlet is None:
        return
    with rasterio.open(path) as dem:
        row, col = rowcol(dem.transform, *outlet)
        if 0 <= row < dem.height and 0 <= col < dem.width:
            return
        x0, y0, x1, y1 = dem.bounds
    raise DataError(
        f"site.outlet {outlet} is outside the DEM {path.name}, which goes from x = {x0:.0f} to {x1:.0f} "
        f"and from y = {y0:.0f} to {y1:.0f}. Give x then y, in the CRS of the DEM",
        code="E201",
    )


dem_file = source("dem", "file", kind="files")(read_file)


def request_hash(bbox: Sequence[float], departments: Sequence[str] = ()) -> str:
    """The 8 characters that name a processed raster: the box (2 decimals) and the departments.

    Parameters
    ----------
    bbox : Sequence[float]
        Box (xmin, ymin, xmax, ymax). From `data.france.bbox_2154`.
    departments : Sequence[str], optional
        Department codes, empty when they do not name the raster. From
        `data.dem.bdalti_departments`.

    Returns
    -------
    str
        First 8 hex digits of the MD5.
    """
    part = "" if not departments else "_" + "_".join(sorted(departments))
    text = f"{bbox[0]:.2f}_{bbox[1]:.2f}_{bbox[2]:.2f}_{bbox[3]:.2f}{part}"
    return hashlib.md5(text.encode()).hexdigest()[:8]


def _part(path: Path) -> Path:
    """The temporary name a file is written under before its rename.

    Parameters
    ----------
    path : Path
        Final file. From `data.dem._ign_hit`.

    Returns
    -------
    Path
        Hidden `.part` path beside it.
    """
    return path.with_name(f".{path.name}.{os.getpid()}.part")


def _ign_hit(
    call: Call, spec: Any, folder: Path, name: str, bbox, stem: str, version: str | None = None
) -> tuple[Path, cache.Row | None]:
    """The processed raster of an IGN source and its cache row, None when it is to be built.

    Parameters
    ----------
    call : Call
        Data folder and lockfile of the run.
    spec : Any
        Entry of `[data.dem]`, whose `refresh` skips the cache.
    folder : Path
        Cache folder of the DEM, `data/dem` under the data root.
    name : str
        Name of the source, `bdalti` or `rgealti`.
    bbox : tuple of float
        Box (xmin, ymin, xmax, ymax) in EPSG:2154, in m, from `data.france.bbox_2154`.
    stem : str
        File name of the processed raster. Set in `data.dem.dem_bdalti` or `data.dem.dem_rgealti`.
    version : str | None, optional
        Processing version the raster must have, None for any. From `data.dem._rge_version`.

    Returns
    -------
    tif : Path
        Path of the processed raster.
    row : cache.Row | None
        Cache row, or None when the raster is to be built.
    """
    processed = folder / "processed"
    processed.mkdir(parents=True, exist_ok=True)
    tif = processed / stem
    row = cached_row(call, "dem", name, bbox, refresh=spec.refresh, product_version=version)
    if row is not None and row.path.name == stem and row.product_version == version:
        return tif, row
    reject_frozen(locked_of(call), f"forbids a download: {key_of('dem', name, None)} is not cached")
    return tif, None


def _record(tif: Path, name: str, bbox, call: Call, source_unit: str, **provenance: Any) -> None:
    """The sidecar of a processed raster just built.

    Parameters
    ----------
    tif : Path
        Processed raster just written. From `data.dem._ign_hit`.
    name : str
        Name of the source.
    bbox : tuple of float
        Box (xmin, ymin, xmax, ymax) in EPSG:2154, in m, from `data.france.bbox_2154`.
    call : Call
        Data folder and lockfile of the run.
    source_unit : str
        Tag of the product, its resolution and format, written as `source_unit`.
    **provenance : Any
        Other values of `data.cache.record`.
    """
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
    """List the department codes the BD ALTI is asked for.

    The codes of `departments`, else those of the French `regions`, else those the box meets.

    Parameters
    ----------
    spec : DemBdAlti
        Departments, regions and country, from `[data.dem]`.
    bbox : tuple of float
        Box (xmin, ymin, xmax, ymax) in EPSG:2154, in m, from `data.france.bbox_2154`.

    Returns
    -------
    list[str]
        Department codes.
    """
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

    Parameters
    ----------
    call : Call
        Bounds, addresses and lockfile of the run.
    code : str
        Department code. Set in `data.dem._archives_of`.
    spec : DemBdAlti
        Entry `bdalti` of `[data.dem]`, whose `crs` filters the service.

    Returns
    -------
    str | None
        Archive name without `.7z`, or None.
    """
    import xml.etree.ElementTree as ET

    if locked_of(call) is not None:
        return None
    params: dict[str, str] = {
        "zone": f"D{code}",
        "format": "ASC",
        "limit": str(http.network_of(call).listing_entries),
    }
    if spec.crs:
        params["crs"] = spec.crs
    server = http.network_of(call).addresses.geoplateforme_downloads
    try:
        response = http.get(call, f"{server}/resource/BDALTI", params)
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
    """The archive of each department, discovered at the Geoplateforme, else from the static index.

    Parameters
    ----------
    call : Call
        Bounds, addresses and lockfile of the run.
    spec : DemBdAlti
        Entry `bdalti` of `[data.dem]`.
    codes : Sequence[str]
        Department codes, from `data.dem.bdalti_departments`.
    raw : Path
        Folder of the downloaded archives. Set in `data.dem.dem_bdalti`.

    Returns
    -------
    list[Path]
        Path of each archive.

    Raises
    ------
    DataError
        When a department has no archive.
    """
    from filelock import FileLock

    index = bdalti_archives()
    paths: list[Path] = []
    for code in codes:
        folder = raw / "bd-alti" / "25m" / f"D{code}"
        folder.mkdir(parents=True, exist_ok=True)
        planned = _discover_archive(call, code, spec) or index.get(code)
        target = folder / f"{planned}.7z" if planned else None
        if not spec.refresh and target is not None and target.is_file() and target.stat().st_size:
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
            if spec.refresh or not (target.is_file() and target.stat().st_size):
                server = http.network_of(call).addresses.geoplateforme_downloads
                http.download(call, f"{server}/download/BDALTI/{planned}/{planned}.7z", target)
        paths.append(target)
    return paths


def _extract(archive: Path, extracted: Path, force: bool) -> list[Path]:
    """The ASC files of one archive, extracted once under `extracted`.

    Parameters
    ----------
    archive : Path
        `.7z` archive of a department. Set in `data.dem.dem_bdalti`.
    extracted : Path
        Folder of the extractions. Set in `data.dem.dem_bdalti`.
    force : bool
        Extract again.

    Returns
    -------
    list[Path]
        Paths of the ASC files.

    Raises
    ------
    DataError
        When no 7z extractor is available.
    """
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
                    # the folder that holds every tile
                    tiles = next(p for p in asc[0].parents if all(q.is_relative_to(p) for q in asc))
                    shutil.move(tiles, dest)
                elif (out / archive.stem).exists():
                    shutil.move(out / archive.stem, dest)
                else:
                    dest.mkdir(parents=True, exist_ok=True)
                    for child in out.iterdir():
                        shutil.move(child, dest / child.name)
            (dest / ".extracted").touch()
        return sorted(dest.rglob("*.asc"))


def _mask_sea(mosaic: np.ndarray) -> np.ndarray:
    """BD ALTI writes the sea as 0 m: a zero region that touches the edge or no-data is sea.

    Parameters
    ----------
    mosaic : np.ndarray
        Elevations in m, (bands, rows, columns) of floats, changed in place. Set in
        `data.dem.dem_bdalti`.

    Returns
    -------
    np.ndarray
        The same array, the sea set to -9999.
    """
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
    """The BD ALTI 25 m over the box: department archives, extracted, merged, sea masked.

    Parameters
    ----------
    spec : DemBdAlti
        Entry `bdalti` of `[data.dem]`.
    request : Request
        Box and CRS asked, and the cache folder.
    call : Call
        Bounds, data folder and lockfile of the run.

    Returns
    -------
    DemLoaded
        DEM in EPSG:2154, state `raw`.

    Raises
    ------
    DataError
        When no department, archive or ASC file is found.
    """
    import rasterio
    from rasterio.merge import merge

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
        asc_files.extend(_extract(archive, folder / "extracted_ign", spec.refresh))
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
    part.replace(tif)
    used = {"departments": codes, "archives": [a.name for a in archives]}
    _record(tif, "bdalti", bbox, call, "bd-alti:25m:ASC", fetch_metadata=used)
    return _loaded(tif, "raw")


def _snap(bbox: Sequence[float], res: float) -> tuple[float, float, float, float]:
    """The box grown outward to whole pixels of `res` metres.

    Parameters
    ----------
    bbox : Sequence[float]
        Box (xmin, ymin, xmax, ymax), in m. From `data.france.bbox_2154`.
    res : float
        Pixel size in m. Set in `data.dem.dem_rgealti`.

    Returns
    -------
    xmin : float
        West edge, in m.
    ymin : float
        South edge, in m.
    xmax : float
        East edge, in m.
    ymax : float
        North edge, in m.
    """
    import math

    x0, y0, x1, y1 = (float(v) for v in bbox)
    return (
        math.floor(x0 / res) * res,
        math.floor(y0 / res) * res,
        math.ceil(x1 / res) * res,
        math.ceil(y1 / res) * res,
    )


def _tiles(snapped: Sequence[float], res: float, px: int):
    """The WMS tiles of the snapped box as `(col0, row0, width, height, box)` in EPSG:2154.

    Parameters
    ----------
    snapped : Sequence[float]
        Box (xmin, ymin, xmax, ymax) on whole pixels, in m, from `data.dem._snap`.
    res : float
        Pixel size in m. Set in `data.dem.dem_rgealti`.
    px : int
        Longest side of a tile, in pixels. From `NetworkNumbers.tile_pixels`.

    Yields
    ------
    tuple
        Column and row of the first pixel, width, height and box of each tile.
    """
    rows, cols = round((snapped[3] - snapped[1]) / res), round((snapped[2] - snapped[0]) / res)
    for r0 in range(0, rows, px):
        h = min(px, rows - r0)
        for c0 in range(0, cols, px):
            w = min(px, cols - c0)
            x0, y1 = snapped[0] + c0 * res, snapped[3] - r0 * res
            yield c0, r0, w, h, (x0, y1 - h * res, x0 + w * res, y1)


def _fetch_tile(call: Call, tile: tuple) -> np.ndarray:
    """One WMS tile as float32, no-data (-99999 and the blend below -9990) as NaN.

    Parameters
    ----------
    call : Call
        Bounds, network numbers and addresses of the request.
    tile : tuple
        Tile `(col0, row0, width, height, box)`, from `data.dem._tiles`.

    Returns
    -------
    np.ndarray
        Elevations in m, (rows, columns) float32, NaN on no-data.

    Raises
    ------
    DataError
        When the service fails or answers another or an unreadable grid.
    """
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
    network = http.network_of(call)
    reason = ""
    for _ in range(network.tile_attempts):
        resp = http.get(call, network.addresses.geoplateforme_wms, params)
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
                    or abs(src.transform.c - box[0]) > network.tile_origin_tolerance
                    or abs(src.transform.f - box[3]) > network.tile_origin_tolerance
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


def mask_rge_alti(data: np.ndarray, numbers: WaterMaskNumbers = WaterMaskNumbers()) -> np.ndarray:
    """NaN on no-data, the flat water plateau (-5 m) and the blend of no-data next to them.

    Parameters
    ----------
    data : np.ndarray
        Elevations of the RGE ALTI in m, NaN on no-data. Set in `data.dem._mask_by_strips`.
    numbers : WaterMaskNumbers, optional
        Reach, width and tolerances of the mask, from `[data.dem.water_mask]`.

    Returns
    -------
    np.ndarray
        Masked copy, float32.
    """
    from scipy import ndimage

    values = np.asarray(data, dtype="float32")
    ones = np.ones((3, 3), dtype=bool)
    with np.errstate(invalid="ignore"):
        seed = np.isnan(values) | (np.abs(values - RGE_ALTI_WATER_M) < numbers.water_tolerance)
        near = ndimage.binary_dilation(seed, structure=ones, iterations=numbers.blend_reach)
        blend = near & (values < RGE_ALTI_WATER_M - numbers.blend_depth)
    rim = ndimage.binary_dilation(blend, structure=ones, iterations=numbers.rim)
    masked = values.copy()
    masked[seed | blend | rim] = np.nan
    return masked


def _mask_by_strips(
    raw, dst, snapped, res: float, outline=None, mask: WaterMaskNumbers = WaterMaskNumbers()
) -> tuple[int, int]:
    """Mask `raw` into `dst` by strips of rows, with a halo. Counts the valid and foreign pixels.

    A pixel is foreign when it is valid and outside `outline`, the French department outlines
    widened by `border.buffer`: there the WMS serves another source, and the pixels are kept as
    the server answered them.

    Parameters
    ----------
    raw : rasterio dataset
        Raster of the tiles, open for reading. Set in `data.dem.dem_rgealti`.
    dst : rasterio dataset
        Masked raster, open for writing. Set in `data.dem.dem_rgealti`.
    snapped : tuple of float
        Box (xmin, ymin, xmax, ymax) of the raster in EPSG:2154, in m, from `data.dem._snap`.
    res : float
        Pixel size in m. Set in `data.dem.dem_rgealti`.
    outline : shapely geometry, optional
        French department outlines in EPSG:2154, None to count no foreign pixel. Set in
        `data.dem.dem_rgealti`.
    mask : WaterMaskNumbers, optional
        Numbers of the water mask, from `[data.dem.water_mask]`.

    Returns
    -------
    valid_n : int
        Number of valid pixels.
    foreign_n : int
        Number of valid pixels outside the outline.
    """
    from rasterio.features import rasterize
    from rasterio.transform import from_origin
    from rasterio.windows import Window

    rows, cols = raw.height, raw.width
    halo = mask.blend_reach + mask.rim  # the farthest a pixel of another strip can act
    valid_n = 0
    foreign_n = 0
    for r0 in range(0, rows, _STRIP_ROWS):
        r1 = min(rows, r0 + _STRIP_ROWS)
        first, last = max(0, r0 - halo), min(rows, r1 + halo)
        block = raw.read(1, window=Window(0, first, cols, last - first))
        block[block <= -9990.0] = np.nan
        core = mask_rge_alti(block, mask)[r0 - first : r1 - first]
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


def foreign_warning(
    bbox, valid_n: int, foreign_n: int, border: BorderNumbers = BorderNumbers()
) -> str | None:
    """Write the warning about pixels outside France.

    It is given when more than `border.warning_share` of the valid pixels lie outside the French
    department outlines, where the RGE ALTI layer serves another source.

    Parameters
    ----------
    bbox : tuple of float
        Box (xmin, ymin, xmax, ymax) in EPSG:2154, in m, from `data.france.bbox_2154`.
    valid_n : int
        Number of valid pixels. From `data.dem._ign_hit` or set in `data.dem.dem_rgealti`.
    foreign_n : int
        Number of valid pixels outside the outlines. From `data.dem._ign_hit` or set in
        `data.dem.dem_rgealti`.
    border : BorderNumbers, optional
        Buffer and share of the warning, from `[data.dem.border]`.

    Returns
    -------
    str | None
        The warning, or None.
    """
    if not valid_n or foreign_n / valid_n <= border.warning_share:
        return None
    return (
        f"RGE ALTI box {tuple(round(v) for v in bbox)}: {100.0 * foreign_n / valid_n:.1f} % of the "
        f"valid pixels lie outside the French department outlines buffered by "
        f"{border.buffer:.0f} m, where the layer serves another source. "
        "They are kept as the server answered"
    )


def _rge_version(spec: DemRgeAlti) -> tuple[str, str]:
    """The processing version of the raster and the suffix of its file name, empty at defaults.

    Parameters
    ----------
    spec : DemRgeAlti
        Entry `rgealti` of `[data.dem]`.

    Returns
    -------
    version : str
        Processing version written in the sidecar.
    suffix : str
        Suffix of the file name.
    """
    if spec.water_mask == WaterMaskNumbers() and spec.border.buffer == BorderNumbers().buffer:
        return RGE_ALTI_PROCESSING_VERSION, ""
    numbers = f"{spec.water_mask.model_dump_json()}{spec.border.buffer}"
    digest = hashlib.md5(numbers.encode()).hexdigest()[:8]
    return f"{RGE_ALTI_PROCESSING_VERSION}-{digest}", f"_{digest}"


def _rge_warnings(bbox, drawn: Mapping[str, Any], border: BorderNumbers) -> tuple[str, ...]:
    """The warnings of an RGE ALTI raster, from the pixel counts its sidecar keeps.

    Parameters
    ----------
    bbox : tuple of float
        Box (xmin, ymin, xmax, ymax) in EPSG:2154, in m, from `data.france.bbox_2154`.
    drawn : Mapping[str, Any]
        Pixel counts of the raster, `valid_pixels` and `outside_france_pixels`. From
        `data.dem._ign_hit` or set in `data.dem.dem_rgealti`.
    border : BorderNumbers
        Buffer and share of the warning, from `[data.dem.border]`.

    Returns
    -------
    tuple[str, ...]
        The warnings, empty when there is none.
    """
    warning = foreign_warning(bbox, drawn["valid_pixels"], drawn["outside_france_pixels"], border)
    return () if warning is None else (warning,)


@source("dem", "rgealti", period="refused", selectors=("extent",), license=IGN_LICENSE)
def dem_rgealti(spec: DemRgeAlti, request: Request, call: Call) -> DemLoaded:
    """The RGE ALTI over the box, from WMS tiles. The box grows outward to whole pixels.

    Parameters
    ----------
    spec : DemRgeAlti
        Entry `rgealti` of `[data.dem]`.
    request : Request
        Box and CRS asked, and the cache folder.
    call : Call
        Bounds, data folder and lockfile of the run.

    Returns
    -------
    DemLoaded
        DEM in EPSG:2154, state `raw`.

    Raises
    ------
    DataError
        When the box is empty, too large or outside France, or holds no elevation.
    """
    import rasterio
    from rasterio.transform import from_origin
    from rasterio.windows import Window

    bbox = france.bbox_2154(request.bbox, request.crs)
    res = RGE_ALTI_DEFAULT_RESOLUTION_M if spec.resolution is None else float(spec.resolution)
    snapped = _snap(bbox, res)
    rows, cols = round((snapped[3] - snapped[1]) / res), round((snapped[2] - snapped[0]) / res)
    if rows <= 0 or cols <= 0:
        raise DataError(f"empty RGE ALTI request: box {bbox}", code="E207")
    if rows * cols > spec.largest_raster:
        advice = ' or use resolution = "5 m"' if res == 1.0 else ""
        raise DataError(
            f"RGE ALTI request of {cols} x {rows} pixels ({rows * cols / 1e6:.0f} million) at "
            f"{res:g} m is above largest_raster, {spec.largest_raster / 1e6:.0f} million pixels. "
            f"Reduce the extent{advice}",
            code="E207",
        )
    if not france.departments_in_bbox(bbox):
        raise DataError(
            f"no French department meets the box {tuple(round(v) for v in bbox)}. "
            "The RGE ALTI covers France only",
            code="E207",
        )
    reach = spec.border.buffer
    departments = france.departments_in_bbox(
        (snapped[0] - reach, snapped[1] - reach, snapped[2] + reach, snapped[3] + reach)
    )
    from shapely.geometry import box as _box

    outline = france.department_geometry(departments).buffer(reach)
    outline = outline.intersection(_box(*snapped))
    if outline.is_empty:
        outline = None
    label = f"{int(res)}m" if res.is_integer() else f"{str(res).replace('.', '_')}m"
    version, suffix = _rge_version(spec)
    stem = f"dem_ign_geoplateforme_rgealti_{label}_{request_hash(bbox)}{suffix}.tif"
    tif, row = _ign_hit(call, spec, request.folder, "rgealti", bbox, stem, version)
    if row is not None:
        return _loaded(tif, "raw", _rge_warnings(bbox, row.fetch_metadata, spec.border))
    network = http.network_of(call)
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
            for tile in _tiles(snapped, res, network.tile_pixels):
                data = _fetch_tile(call, tile)
                raw.write(
                    np.where(np.isfinite(data), data, _NODATA).astype("float32"),
                    1,
                    window=Window(tile[0], tile[1], tile[2], tile[3]),
                )
        part = _part(tif)
        with rasterio.open(str(raw_path)) as raw, rasterio.open(str(part), "w", **profile) as dst:
            valid_n, foreign_n = _mask_by_strips(raw, dst, snapped, res, outline, spec.water_mask)
        if valid_n == 0:
            part.unlink(missing_ok=True)
            raise DataError(
                f"RGE ALTI holds no elevation over the box {bbox} (sea or no coverage)", code="E204"
            )
        part.replace(tif)
    drawn = {
        "layer": RGE_ALTI_WMS_LAYER,
        "url": network.addresses.geoplateforme_wms,
        "snapped_bbox": list(snapped),
        "valid_pixels": valid_n,
        "outside_france_pixels": foreign_n,
        "outside_france_buffer_m": spec.border.buffer,
    }
    _record(
        tif,
        "rgealti",
        bbox,
        call,
        f"rge-alti:{label}:GEOTIFF",
        product_version=version,
        fetch_metadata=drawn,
    )
    return _loaded(tif, "raw", _rge_warnings(bbox, drawn, spec.border))


SOURCES = {
    "dem_file": dem_file,
    "dem_url": url_source("dem", read_file),
    "dem_bdalti": dem_bdalti,
    "dem_rgealti": dem_rgealti,
}
SECTIONS = {"dem": DemData}
