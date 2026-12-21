"""Land cover maps: curve number, sealed share and infiltration ratio.

A `file` or `url` entry is a raster read as it is. The other entries build the map from a land
cover: `land_cover` reads a raster of a named legend, `worldcover` the ESA WorldCover 10 m
tiles, `ocsge` the OCS GE cover polygons. A curve number goes through the ESA CCI pivot
below and the GCN250 row of its soil group: each class of another legend points to exactly
one CCI class, so each curve number is a published row of Jaafar et al. (2019, Scientific
Data 6:145), never a mean. Sealed, built-up, water and snow classes point to nothing (0):
the sealed share has its own map. A built map is written under a digest of what it is built
from, and read back by the next run. The OCS GE archives are kept in `<data root>/ocsge`.
"""

from __future__ import annotations

import functools
import hashlib
import json
import math
import os
import re
import tempfile
from pathlib import Path
from typing import Annotated, Any, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from hydromodpy.call import Call, OutOfBounds, require_path
from hydromodpy.errors import ConfigError, DataError
from hydromodpy.terrain.dem import read_raster

from . import cache, france, http
from .lock import key_of, locked_of, reject_frozen
from .rasters import RasterLoaded, read_user_raster
from .source import Loaded, Request, UrlOptions, source, url_source

SOIL_GROUPS = ("A", "B", "C", "D")
LEFT_OUT = 0
NODATA = -1.0
CCI_CURVE_NUMBERS: dict[int, tuple[int, int, int, int] | None] = {
    10: (57, 68, 75, 78), 11: (57, 68, 75, 78), 12: (49, 65, 75, 79), 20: (61, 71, 77, 80),
    30: (49, 64, 74, 79), 40: (46, 63, 74, 79), 50: (31, 56, 70, 77), 60: (35, 59, 72, 79),
    61: (35, 59, 72, 79), 62: (42, 63, 75, 81), 70: (35, 59, 72, 79), 71: (35, 59, 72, 79),
    72: (49, 68, 78, 84), 80: (44, 64, 76, 82), 81: (44, 64, 76, 82), 82: (53, 70, 80, 85),
    90: (41, 62, 75, 81), 100: (37, 60, 73, 79), 110: (38, 60, 73, 80), 120: (48, 66, 77, 83),
    121: (48, 65, 77, 83), 122: (48, 67, 78, 83), 130: (54, 71, 81, 86), 140: (54, 71, 81, 86),
    150: (71, 82, 88, 92), 152: (72, 82, 88, 92), 153: (71, 82, 88, 92), 160: (47, 66, 77, 83),
    170: (46, 65, 76, 82), 180: (57, 72, 82, 86), 190: (70, 82, 88, 91), 200: (77, 86, 91, 94),
    201: (85, 90, 93, 94), 202: (77, 86, 91, 94), 210: None, 220: None,
}  # fmt: skip
"""ESA CCI class to its GCN250 curve numbers for soil groups A to D (AMC II, Ia = 0.2 S)."""

HYSOGS_CODES = {1: 0, 2: 1, 3: 2, 4: 3, 11: 3, 12: 3, 13: 3, 14: 3}
"""HYSOGs250m value to the column of a soil group. 11 to 14 are the dual groups, read as D."""

WORLDCOVER_TO_CCI = {
    "10": 90, "20": 120, "30": 130, "40": 10, "50": LEFT_OUT, "60": 200, "70": LEFT_OUT,
    "80": LEFT_OUT, "90": 180, "95": 170, "100": 140,
}  # fmt: skip
CLC_TO_CCI = {
    "111": 0, "112": 0, "121": 0, "122": 0, "123": 0, "124": 0, "131": 200, "132": 200,
    "133": 200, "141": 11, "142": 11, "211": 10, "212": 20, "213": 20, "221": 12, "222": 12,
    "223": 12, "231": 11, "241": 10, "242": 10, "243": 30, "244": 12, "311": 60, "312": 70,
    "313": 90, "321": 130, "322": 120, "323": 121, "324": 100, "331": 202, "332": 201,
    "333": 150, "334": 150, "335": 0, "411": 180, "412": 180, "421": 180, "422": 0, "423": 0,
    "511": 0, "512": 0, "521": 0, "522": 0, "523": 0,
}  # fmt: skip
OCSGE_TO_CCI = {
    "CS1.1.1": 0, "CS1.1.2.1": 202, "CS1.1.2.2": 200, "CS1.2.1": 200, "CS1.2.2": 0,
    "CS1.2.3": 0, "CS2.1.1.1": 60, "CS2.1.1.2": 70, "CS2.1.1.3": 90, "CS2.1.2": 120,
    "CS2.1.3": 12, "CS2.2.1": 11, "CS2.2.2": 140,
}  # fmt: skip
CROSSWALKS = {
    "cci": {str(code): (LEFT_OUT if code == 190 else code) for code in CCI_CURVE_NUMBERS},
    "worldcover": WORLDCOVER_TO_CCI,
    "clc": CLC_TO_CCI,
    "ocsge": OCSGE_TO_CCI,
}
"""Each legend to the pivot. CCI 190, urban, is left to the sealed share like every sealed class."""


def pivot_of(code: str, crosswalk: dict[str, int]) -> int | None:
    """The CCI class of `code`. OCS GE codes nest, so the longest key that starts it wins."""
    if code in crosswalk:
        return crosswalk[code]
    if not code.startswith("CS"):
        return None
    keys = [k for k in crosswalk if k.startswith("CS") and code.startswith(k)]
    return crosswalk[max(keys, key=len)] if keys else None


def crosswalk_of(nomenclature: str, classes: dict[str, int]) -> dict[str, int]:
    """The crosswalk of `nomenclature` with the rows of the section written over it."""
    return {**CROSSWALKS.get(nomenclature, {}), **classes}


def coded(values: np.ndarray, nodata: Any) -> tuple[np.ndarray, list[str]]:
    """The pixels of a class grid as indices into their distinct codes, -1 at nodata."""
    valid = np.ones(values.shape, dtype=bool) if nodata is None else values != nodata
    codes, inverse = np.unique(values[valid], return_inverse=True)
    classes = np.full(values.shape, -1, dtype=np.int64)
    classes[valid] = inverse
    return classes, [str(int(code)) for code in codes]


def soil_groups(shape, transform, crs: str, *, hsg: str | None, hsg_path: Path | None):
    """The column (0 for A to 3 for D) of each pixel of a grid, -1 where the group is unknown."""
    if hsg is not None:
        return np.full(shape, SOIL_GROUPS.index(hsg), dtype=np.int8)
    import rasterio
    from rasterio.warp import Resampling, reproject

    codes = np.full(shape, 255, dtype=np.uint8)
    with rasterio.open(str(hsg_path)) as src:
        reproject(
            source=rasterio.band(src, 1),
            destination=codes,
            dst_transform=transform,
            dst_crs=crs,
            dst_nodata=255,
            resampling=Resampling.nearest,
        )
    table = np.full(256, -1, dtype=np.int8)
    for code, column in HYSOGS_CODES.items():
        table[code] = column
    return table[codes]


def curve_number_grid(classes, labels, crosswalk, groups, *, section: str) -> np.ndarray:
    """The curve number of each pixel, NODATA where its class or soil group gives none."""
    counts = np.bincount(classes[classes >= 0], minlength=len(labels))
    pivots = [pivot_of(label, crosswalk) for label in labels]
    unmatched = [i for i, pivot in enumerate(pivots) if pivot is None and counts[i] > 0]
    if unmatched:
        listed = ", ".join(
            f"{labels[i]} ({100 * counts[i] / counts.sum():.1f} %)"
            for i in sorted(unmatched, key=lambda i: -counts[i])
        )
        raise DataError(
            f"{section} sends the classes {listed} of the area to no ESA CCI class: add each under classes",
            code="E209",
        )
    table = np.full((len(labels) + 1, len(SOIL_GROUPS)), NODATA, dtype=np.float32)
    for i, pivot in enumerate(pivots):
        rows = None if pivot in (None, LEFT_OUT) else CCI_CURVE_NUMBERS.get(pivot)
        if rows is not None:
            table[i, :] = rows
    grid = table[np.where(classes >= 0, classes, len(labels)), np.clip(groups, 0, None)]
    return np.where(groups >= 0, grid, NODATA).astype(np.float32)


def ratio_of(code: str, ratios: dict[str, float]) -> float | None:
    """The ratio of cover `code`: the longest key that starts it, None when no key does."""
    keys = [key for key in ratios if code.startswith(key)]
    return ratios[max(keys, key=len)] if keys else None


OCSGE_ORIGIN = "https://data.geopf.fr/telechargement/resource/OCSGE"
SEALED_COVERS = ("CS1.1.1.1", "CS1.1.1.2")
EDITIONS_TAG = "ocsge_editions"
PIXEL_M = 10.0
WORLDCOVER_ORIGIN = "https://esa-worldcover.s3.eu-central-1.amazonaws.com"
WORLDCOVER_VERSIONS = {2020: "v100", 2021: "v200"}
TILE_DEGREES = 3
BUILT_UP_CLASS = 50


def ocsge_editions(listing: str, code: str) -> dict[int, str]:
    """The OCS GE 2.0 editions of department `code` in the listing page, year to package."""
    pattern = re.compile(rf"<title>(OCS-GE_2-0__GPKG_LAMB93_D{code}_(\d{{4}})-\d\d-\d\d)</title>")
    return {int(year): name for name, year in pattern.findall(listing)}


def ocsge_edition(listing: str, code: str, year: int | None) -> str:
    """The package of the latest edition of `code` not after `year`, or the latest."""
    served = ocsge_editions(listing, code)
    held = [y for y in served if year is None or y <= year]
    if not held:
        raise DataError(
            f"OCS GE 2.0 has no edition of department {code} up to {year}, and the IGN serves "
            f"{sorted(served) or 'none'}. Write a later year, or give the map as a file",
            code="E204",
        )
    return served[max(held)]


def editions_of(path: Path) -> str | None:
    """The OCS GE editions a built map carries in its `ocsge_editions` tag, None when it has none."""
    import rasterio

    with rasterio.open(str(path)) as dataset:
        return dataset.tags().get(EDITIONS_TAG) or None


def cover_polygons(archive: Path, bbox, covers=None):
    """The cover polygons of an archive inside `bbox`, EPSG:2154, with their `code_cs`."""
    import geopandas as gpd
    import py7zr

    with py7zr.SevenZipFile(archive) as packed:
        targets = [n for n in packed.getnames() if n.endswith("/OCCUPATION_SOL.gpkg")]
        if not targets:
            raise DataError(f"{archive.name} holds no OCCUPATION_SOL layer", code="E204")
        with tempfile.TemporaryDirectory(dir=archive.parent) as scratch:
            packed.extract(path=scratch, targets=targets)
            where = None
            if covers is not None:
                where = f"code_cs IN ({', '.join(chr(39) + c + chr(39) for c in covers)})"
            frame = gpd.read_file(
                Path(scratch) / targets[0], bbox=bbox, where=where, columns=["code_cs"]
            )
    return frame.to_crs("EPSG:2154") if frame.crs is not None else frame.set_crs("EPSG:2154")


def department_archives(call: Call, bbox, year: int | None, variable: str, source_name: str):
    """The archive of each department `bbox` meets, downloaded once, and its edition name."""
    from filelock import FileLock

    codes = france.departments_in_bbox(bbox)
    if not codes:
        raise DataError(
            f"no French department meets the box {tuple(round(v) for v in bbox)}. "
            "Use a source that covers the area, or a file",
            code="E207",
        )
    folder = call.data_root / "ocsge"
    folder.mkdir(parents=True, exist_ok=True)
    archives, editions = [], []
    for code in codes:
        listing = http.get(call, f"{OCSGE_ORIGIN}?zone=D{code}").text
        name = ocsge_edition(listing, code, year)
        editions.append(name)
        archive = folder / f"{name}.7z"
        with FileLock(f"{archive}.lock"):
            if not archive.exists():
                reject_frozen(
                    locked_of(call),
                    f"forbids a download: {key_of(variable, source_name, None)} needs the "
                    f"archive {name}, which is not in the data cache",
                )
                http.download(
                    call,
                    f"https://data.geopf.fr/telechargement/download/OCSGE/{name}/{name}.7z",
                    archive,
                )
        archives.append(archive)
    return archives, editions


def ocsge_grid(bbox):
    """The 10 m grid of `bbox` (EPSG:2154): its transform, height and width."""
    from rasterio.transform import from_origin

    xmin = np.floor(bbox[0] / PIXEL_M) * PIXEL_M
    ymax = np.ceil(bbox[3] / PIXEL_M) * PIXEL_M
    width = int(np.ceil((bbox[2] - xmin) / PIXEL_M))
    height = int(np.ceil((ymax - bbox[1]) / PIXEL_M))
    return from_origin(xmin, ymax, PIXEL_M, PIXEL_M), height, width


def write_grid(target: Path, grid, transform, crs: str, tags: dict | None = None) -> Path:
    """Write one float32 band with its tags through a part file, and return `target`."""
    import rasterio

    part = target.with_name(f".{target.name}.{os.getpid()}.part")
    with rasterio.open(
        part, "w", driver="GTiff", width=grid.shape[1], height=grid.shape[0], count=1,
        dtype="float32", crs=crs, transform=transform, nodata=NODATA, compress="deflate",
    ) as out:  # fmt: skip
        out.write(grid.astype("float32"), 1)
        if tags:
            out.update_tags(**tags)
    os.replace(part, target)
    return target


def burn_map(target: Path, bbox, shapes, *, fill: float, editions: list[str]) -> Path:
    """Burn `(geometry, value)` pairs on the 10 m grid of `bbox` (EPSG:2154)."""
    from rasterio.features import rasterize

    transform, height, width = ocsge_grid(bbox)
    grid = np.full((height, width), fill, dtype="float32")
    shapes = list(shapes)
    if shapes:
        grid = rasterize(
            shapes, out_shape=(height, width), transform=transform, fill=fill, dtype="float32"
        )
    return write_grid(target, grid, transform, "EPSG:2154", {EDITIONS_TAG: " ".join(editions)})


def worldcover_tiles(bbox) -> list[str]:
    """The names of the 3x3 degree WorldCover tiles that meet `bbox` (lon/lat)."""
    names = []
    lat0 = math.floor(bbox[1] / TILE_DEGREES) * TILE_DEGREES
    lon0 = math.floor(bbox[0] / TILE_DEGREES) * TILE_DEGREES
    for lat in range(lat0, math.ceil(bbox[3] / TILE_DEGREES) * TILE_DEGREES, TILE_DEGREES):
        for lon in range(lon0, math.ceil(bbox[2] / TILE_DEGREES) * TILE_DEGREES, TILE_DEGREES):
            names.append(
                f"{'N' if lat >= 0 else 'S'}{abs(lat):02d}{'E' if lon >= 0 else 'W'}{abs(lon):03d}"
            )
    return names


def worldcover_url(name: str, year: int) -> str:
    """The URL of one WorldCover map tile of `year`."""
    version = WORLDCOVER_VERSIONS[year]
    return f"{WORLDCOVER_ORIGIN}/{version}/{year}/map/ESA_WorldCover_10m_{year}_{version}_{name}_Map.tif"


def worldcover_classes(call: Call, bbox, year: int):
    """The class of each 10 m pixel of `bbox` (EPSG:4326), 0 where none, and its transform."""
    import rasterio
    from rasterio.errors import RasterioIOError
    from rasterio.merge import merge

    paths = []
    for name in worldcover_tiles(bbox):
        url = f"/vsicurl/{http.resolve(call, worldcover_url(name, year)).url}"
        try:
            paths.append(rasterio.open(url))
        except RasterioIOError as error:
            # the bucket answers 404 over open sea, where there is no tile: that one is skipped
            if "404" not in str(error):
                raise DataError(
                    f"WorldCover tile {name} of {WORLDCOVER_ORIGIN} could not be read: {error}. "
                    "A failed download is never an empty map: check the connection and try again",
                    code="E204",
                ) from error
    if not paths:
        raise DataError(
            f"WorldCover {year} has no tile over the box {bbox}: only 404 answers came. "
            "The box lies on open sea, narrow the extent",
            code="E204",
        )
    try:
        classes, transform = merge(paths, bounds=bbox, nodata=0)
    finally:
        for dataset in paths:
            dataset.close()
    return classes[0], transform


_CRS_DOC = "CRS of a raster that declares none. Only a value written here is used."
_MASK = Field(None, description="Polygon file the map is built over. Default: watershed.")
_REFRESH = Field(False, description="Build the map again instead of reading the cache.")
_CC_YEAR = Field(2021, description="Map read, 2020 (v100) or 2021 (v200).")


class _Entry(BaseModel):
    """The base of every land cover source entry."""

    model_config = ConfigDict(extra="forbid")


class MapFile(_Entry):
    """A raster of the user, read as it is."""

    source: Literal["file"] = "file"
    path: Path = Field(
        description="Raster file. Relative: project folder, workspace:<name> reads data/<variable>/<name>."
    )
    default_crs: str = Field("EPSG:2154", description=_CRS_DOC)


class MapUrl(UrlOptions):
    """A raster at a URL, downloaded once into the data cache."""

    model_config = ConfigDict(extra="forbid")
    source: Literal["url"] = "url"


class _FromCover(_Entry):
    """What every source that builds the curve number from a land cover reads."""

    hsg: Literal["A", "B", "C", "D"] | None = Field(
        None, description="Soil group of the whole area, A to D."
    )
    hsg_path: Path | None = Field(
        None,
        description="HYSOGs250m raster: codes 1-4 give A-D, 11-14 read as D, no-data as unknown.",
    )
    classes: dict[str, int] = Field(
        default_factory=dict,
        description='Classes sent to another CCI class than the crosswalk, as { "30" = 11 }. 0 leaves a class out.',
    )
    mask_path: Path | None = _MASK
    force_refresh: bool = _REFRESH

    @field_validator("classes")
    @classmethod
    def _classes_point_to_the_pivot(cls, classes: dict[str, int]) -> dict[str, int]:
        unknown = {k: v for k, v in classes.items() if v != LEFT_OUT and v not in CCI_CURVE_NUMBERS}
        if unknown:
            raise ValueError(
                f"classes sends {unknown} to no ESA CCI class: write a CCI code, or 0 to leave it out"
            )
        return classes

    @model_validator(mode="after")
    def _one_soil_group(self) -> _FromCover:
        if (self.hsg is None) == (self.hsg_path is None):
            raise ValueError(
                f"the curve number needs a soil group: write hsg ({chr(44).join(SOIL_GROUPS)}) or hsg_path"
            )
        return self


class CurveNumberLandCover(_FromCover):
    """A land cover raster of the user, read through its legend `nomenclature`."""

    source: Literal["land_cover"] = "land_cover"
    path: Path = Field(description="Land cover raster, one class code per pixel.")
    nomenclature: Literal["cci", "worldcover", "clc", "custom"] = Field(
        description="Legend of the raster. custom: classes maps every class."
    )
    default_crs: str = Field("EPSG:2154", description=_CRS_DOC)


class CurveNumberWorldcover(_FromCover):
    """ESA WorldCover, its classes sent to the ESA CCI pivot, 10 m."""

    source: Literal["worldcover"] = "worldcover"
    year: Literal[2020, 2021] = _CC_YEAR


class CurveNumberOcsge(_FromCover):
    """OCS GE of the IGN, its covers sent to the ESA CCI pivot, 10 m, France."""

    source: Literal["ocsge"] = "ocsge"
    year: int = Field(ge=2000, le=2100, description="Latest edition read, up to this year.")


class CurveNumberData(_Entry):
    """[data.curve_number]: exactly one source of the curve number."""

    sources: list[
        Annotated[
            MapFile | MapUrl | CurveNumberLandCover | CurveNumberWorldcover | CurveNumberOcsge,
            Field(discriminator="source"),
        ]
    ] = Field(min_length=1, max_length=1, description="Exactly one curve number source.")


class ImperviousOcsge(_Entry):
    """OCS GE of the IGN, its sealed covers rasterized at 10 m."""

    source: Literal["ocsge"] = "ocsge"
    year: int = Field(ge=2000, le=2100, description="Latest edition read, up to this year.")
    mask_path: Path | None = _MASK
    force_refresh: bool = _REFRESH


class ImperviousWorldcover(_Entry):
    """ESA WorldCover, its built-up class read as sealed, 10 m."""

    source: Literal["worldcover"] = "worldcover"
    year: Literal[2020, 2021] = _CC_YEAR
    mask_path: Path | None = _MASK
    force_refresh: bool = _REFRESH


class ImperviousData(_Entry):
    """[data.impervious]: exactly one source of the sealed share, 0 to 1 per pixel."""

    sources: list[
        Annotated[
            MapFile | MapUrl | ImperviousOcsge | ImperviousWorldcover, Field(discriminator="source")
        ]
    ] = Field(min_length=1, max_length=1, description="Exactly one source of the sealed share.")


COVER_KEY = re.compile(r"^CS(\d+(\.\d+)*)?$")


class InfiltrationRatioOcsge(_Entry):
    """OCS GE of the IGN, each cover given the ratio the section writes for it, 10 m."""

    source: Literal["ocsge"] = "ocsge"
    year: int = Field(ge=2000, le=2100, description="Latest edition read, up to this year.")
    ratios: dict[str, float] = Field(
        min_length=1,
        description="Ratio, 0 to 1, of each OCS GE cover by its code or the start of one. The "
        'longest key that starts a code wins, "CS" gives every cover left.',
    )
    mask_path: Path | None = _MASK
    force_refresh: bool = _REFRESH

    @field_validator("ratios")
    @classmethod
    def _ratios_name_covers_between_0_and_1(cls, ratios: dict[str, float]) -> dict[str, float]:
        bad = [k for k in ratios if not COVER_KEY.match(k)]
        if bad:
            raise ValueError(
                f"ratios names {bad}, which start no OCS GE cover code: write keys such as 'CS2.1.1.1' or 'CS'"
            )
        sealed = [k for k in ratios if k.startswith("CS1.1.1")]
        if sealed:
            raise ValueError(
                f"ratios names {sealed}, the sealed covers {list(SEALED_COVERS)}: left to [data.impervious]"
            )
        outside = {k: v for k, v in ratios.items() if not 0.0 <= v <= 1.0}
        if outside:
            raise ValueError(f"ratios {outside} leave 0 to 1: a ratio is a share.")
        return ratios


class InfiltrationRatioData(_Entry):
    """[data.infiltration_ratio]: exactly one source of the ratio, 0 to 1 per pixel."""

    sources: list[
        Annotated[MapFile | MapUrl | InfiltrationRatioOcsge, Field(discriminator="source")]
    ] = Field(min_length=1, max_length=1, description="Exactly one source of the ratio.")


def _box(request: Request, crs: str) -> tuple[float, float, float, float]:
    """The box of the request in `crs`."""
    if request.bbox is None:
        raise DataError(
            f"{request.variable} builds a map over the box of the watershed, and the request "
            "carries none. Run it from a project, or set mask_path",
            code="E207",
        )
    box = tuple(float(v) for v in request.bbox)
    if request.crs is None or request.crs == crs:
        return box
    from pyproj import CRS, Transformer

    src, dst = CRS.from_user_input(request.crs), CRS.from_user_input(crs)
    if src.equals(dst):
        return box
    return tuple(Transformer.from_crs(src, dst, always_xy=True).transform_bounds(*box))


def _hsg_path(spec: Any, call: Call) -> Path | None:
    """The absolute, bounds-checked path of the HYSOGs raster of the entry, or None."""
    if spec.hsg_path is None:
        return None
    path = spec.hsg_path if spec.hsg_path.is_absolute() else call.data_root / spec.hsg_path
    try:
        require_path(call.bounds, path, "curve_number hsg_path")
    except OutOfBounds as error:
        raise ConfigError(str(error), code="E107") from error
    return path


def _digest(*parts: Any, hsg_path: Path | None = None) -> str:
    """A short digest of what a map is built from, the soil group file by size and date."""
    stamp = None
    if hsg_path is not None and hsg_path.exists():
        stat = hsg_path.stat()
        stamp = (str(hsg_path), stat.st_size, int(stat.st_mtime))
    text = json.dumps([*(repr(p) for p in parts), stamp], sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def _answer(variable: str, name: str, target: Path, call: Call, build, force: bool) -> Loaded:
    """The map at `target`, built by `build(target)` when it is not there. Frozen: not built."""
    target.parent.mkdir(parents=True, exist_ok=True)
    if force or not target.exists():
        reject_frozen(
            locked_of(call),
            f"forbids a download: {key_of(variable, name, None)} is not in the data cache",
        )
        # The wrapper of `source` records a file with no sidecar as fetched by this request.
        cache.sidecar_path_for(target).unlink(missing_ok=True)
        build(target)
    return RasterLoaded(variable=variable, rasters=(read_raster(target),), files=(target,))


def _version_editions(variable: str, name: str, target: Path, call: Call) -> None:
    """The OCS GE editions of a map as the `product_version` of its sidecar, once built.

    A frozen run records again: it checks the pin, and the sidecar keeps its content.
    """
    version = editions_of(target)
    if version is None:
        return
    locked = locked_of(call)
    if locked is None and cache.read_sidecar(target).product_version == version:
        return
    cache.record(
        call.data_root,
        target,
        variable=variable,
        source=name,
        product_version=version,
        locked=locked,
    )


def _user_file(variable: str):
    """The `file` source of one raster variable, and the read behind its `url` source."""

    def read(spec: Any, request: Request, call: Call) -> RasterLoaded:
        return read_user_raster(variable, spec, call)

    return source(variable, "file", kind="files")(read), read


LICENCE = {"ocsge": "etalab-2.0", "worldcover": "CC-BY-4.0"}
"""The SPDX licence each downloading provider states; `land_cover` reads a local file and states none."""


def _land_source(variable: str, name: str):
    """The decorator of one land cover source that builds its map from a cover."""
    sealing = source(
        variable,
        name,
        kind="files",
        period="refused",
        selectors=("extent",),
        license=LICENCE.get(name),
    )

    def wrap(fn):
        sealed = sealing(fn)

        @functools.wraps(fn)
        def run(spec: Any, request: Request, call: Call) -> Loaded:
            loaded = sealed(spec, request, call)
            _version_editions(variable, name, loaded.files[0], call)
            return loaded

        return run

    return wrap


curve_number_file, _read_curve_number = _user_file("curve_number")
impervious_file, _read_impervious = _user_file("impervious")
infiltration_ratio_file, _read_infiltration_ratio = _user_file("infiltration_ratio")


def _curve_map(
    name: str, legend: str, spec, request: Request, call: Call, target: Path, covers, tags=None
):
    """The curve number map at `target` from `covers()`: classes, labels, transform, crs, tags."""
    hsg_path = _hsg_path(spec, call)

    def build(path: Path) -> None:
        classes, labels, transform, crs, extra = covers()
        groups = soil_groups(classes.shape, transform, crs, hsg=spec.hsg, hsg_path=hsg_path)
        grid = curve_number_grid(
            classes,
            labels,
            crosswalk_of(legend, spec.classes),
            groups,
            section="[data.curve_number]",
        )
        write_grid(path, grid, transform, crs, {**(tags or {}), **extra})

    return _answer("curve_number", name, target, call, build, spec.force_refresh)


@_land_source("curve_number", "land_cover")
def curve_number_land_cover(spec: CurveNumberLandCover, request: Request, call: Call) -> Loaded:
    """The curve number of the user's land cover raster over the box of the request."""
    import rasterio
    from rasterio.warp import transform_bounds
    from rasterio.windows import from_bounds

    bbox = _box(request, "EPSG:4326")
    path = (spec.path if spec.path.is_absolute() else call.data_root / spec.path).resolve()
    digest = _digest(
        bbox, str(path), spec.nomenclature, spec.hsg, spec.classes, hsg_path=_hsg_path(spec, call)
    )
    target = request.folder / f"curve_number_land_cover_{digest}.tif"

    def covers():
        with rasterio.open(str(path)) as src:
            crs = str(src.crs) if src.crs else spec.default_crs
            window = from_bounds(*transform_bounds("EPSG:4326", crs, *bbox), src.transform)
            window = window.round_offsets().round_lengths()
            values = src.read(1, window=window, boundless=True, fill_value=src.nodata or 0)
            transform, nodata = src.window_transform(window), src.nodata
        classes, labels = coded(values, nodata)
        return classes, labels, transform, crs, {}

    return _curve_map("land_cover", spec.nomenclature, spec, request, call, target, covers)


@_land_source("curve_number", "worldcover")
def curve_number_worldcover(spec: CurveNumberWorldcover, request: Request, call: Call) -> Loaded:
    """The curve number of ESA WorldCover over the box of the request."""
    bbox = _box(request, "EPSG:4326")
    digest = _digest(bbox, spec.year, spec.hsg, spec.classes, hsg_path=_hsg_path(spec, call))
    target = request.folder / f"curve_number_worldcover_{spec.year}_{digest}.tif"

    def covers():
        values, transform = worldcover_classes(call, bbox, spec.year)
        classes, labels = coded(values, 0)
        return classes, labels, transform, "EPSG:4326", {}

    return _curve_map("worldcover", "worldcover", spec, request, call, target, covers)


@_land_source("curve_number", "ocsge")
def curve_number_ocsge(spec: CurveNumberOcsge, request: Request, call: Call) -> Loaded:
    """The curve number of OCS GE over the box of the request, on its 10 m grid."""
    import pandas as pd
    from rasterio.features import rasterize

    bbox = _box(request, "EPSG:2154")
    digest = _digest(bbox, spec.year, spec.hsg, spec.classes, hsg_path=_hsg_path(spec, call))
    target = request.folder / f"curve_number_ocsge_{spec.year}_{digest}.tif"
    editions: list[str] = []

    def covers():
        archives, found = department_archives(call, bbox, spec.year, "curve_number", "ocsge")
        editions.extend(found)
        frame = pd.concat([cover_polygons(a, bbox) for a in archives])
        labels = sorted({str(c) for c in frame["code_cs"]})
        index = {label: i for i, label in enumerate(labels)}
        transform, height, width = ocsge_grid(bbox)
        classes = np.full((height, width), -1, dtype=np.int64)
        if not frame.empty:
            classes = rasterize(
                zip(frame.geometry, frame["code_cs"].map(lambda c: index[str(c)]), strict=True),
                out_shape=(height, width), transform=transform, fill=-1, dtype="int32",
            ).astype(np.int64)  # fmt: skip
        return classes, labels, transform, "EPSG:2154", {EDITIONS_TAG: " ".join(editions)}

    return _curve_map("ocsge", "ocsge", spec, request, call, target, covers)


@_land_source("impervious", "ocsge")
def impervious_ocsge(spec: ImperviousOcsge, request: Request, call: Call) -> Loaded:
    """The sealed share of OCS GE: 1 on a sealed pixel, 0 elsewhere, at 10 m."""
    import pandas as pd

    bbox = _box(request, "EPSG:2154")
    target = request.folder / f"impervious_ocsge_{spec.year}_{_digest(bbox, spec.year)}.tif"

    def build(path: Path) -> None:
        archives, editions = department_archives(call, bbox, spec.year, "impervious", "ocsge")
        sealed = pd.concat([cover_polygons(a, bbox, SEALED_COVERS) for a in archives])
        burn_map(path, bbox, ((g, 1.0) for g in sealed.geometry), fill=0.0, editions=editions)

    return _answer("impervious", "ocsge", target, call, build, spec.force_refresh)


@_land_source("impervious", "worldcover")
def impervious_worldcover(spec: ImperviousWorldcover, request: Request, call: Call) -> Loaded:
    """The sealed share of WorldCover: its built-up class is 1, every other class 0."""
    bbox = _box(request, "EPSG:4326")
    target = request.folder / f"impervious_worldcover_{spec.year}_{_digest(bbox, spec.year)}.tif"

    def build(path: Path) -> None:
        classes, transform = worldcover_classes(call, bbox, spec.year)
        sealed = np.where(classes == 0, -1.0, (classes == BUILT_UP_CLASS).astype("float32"))
        write_grid(path, sealed, transform, "EPSG:4326")

    return _answer("impervious", "worldcover", target, call, build, spec.force_refresh)


@_land_source("infiltration_ratio", "ocsge")
def infiltration_ratio_ocsge(spec: InfiltrationRatioOcsge, request: Request, call: Call) -> Loaded:
    """The ratio of each OCS GE cover by its longest key. Sealed covers stay no data."""
    import pandas as pd

    bbox = _box(request, "EPSG:2154")
    digest = _digest(bbox, spec.year, json.dumps(spec.ratios, sort_keys=True))
    target = request.folder / f"infiltration_ratio_ocsge_{spec.year}_{digest}.tif"

    def build(path: Path) -> None:
        archives, editions = department_archives(
            call, bbox, spec.year, "infiltration_ratio", "ocsge"
        )
        covers = pd.concat([cover_polygons(a, bbox) for a in archives])
        covers = covers[~covers["code_cs"].isin(SEALED_COVERS)]
        values = covers["code_cs"].map(lambda code: ratio_of(str(code), spec.ratios))
        missing = covers[values.isna()]
        if not missing.empty:
            area = missing.geometry.area.groupby(missing["code_cs"]).sum()
            share = area / covers.geometry.area.sum()
            listed = ", ".join(f"{c} ({100 * s:.1f} %)" for c, s in share.sort_values().items())
            raise DataError(
                f"[data.infiltration_ratio] ratios gives no value to the covers {listed} of the area",
                code="E209",
            )
        burn_map(
            path,
            bbox,
            zip(covers.geometry, values.astype(float), strict=True),
            fill=-1.0,
            editions=editions,
        )

    return _answer("infiltration_ratio", "ocsge", target, call, build, spec.force_refresh)


SOURCES = {
    "curve_number_file": curve_number_file,
    "curve_number_url": url_source("curve_number", _read_curve_number),
    "curve_number_land_cover": curve_number_land_cover,
    "curve_number_ocsge": curve_number_ocsge,
    "curve_number_worldcover": curve_number_worldcover,
    "impervious_file": impervious_file,
    "impervious_url": url_source("impervious", _read_impervious),
    "impervious_ocsge": impervious_ocsge,
    "impervious_worldcover": impervious_worldcover,
    "infiltration_ratio_file": infiltration_ratio_file,
    "infiltration_ratio_url": url_source("infiltration_ratio", _read_infiltration_ratio),
    "infiltration_ratio_ocsge": infiltration_ratio_ocsge,
}
SECTIONS = {
    "curve_number": CurveNumberData,
    "impervious": ImperviousData,
    "infiltration_ratio": InfiltrationRatioData,
}
