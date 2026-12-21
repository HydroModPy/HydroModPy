"""Land cover maps: curve number, sealed share and infiltration ratio.

A `file` or `url` entry is a raster read as it is. The other entries build the map from a
land cover. `land_cover` reads the raster of a named legend, `worldcover` the 10 m tiles of
ESA WorldCover, `ocsge` the cover polygons of OCS GE. A curve number goes through the ESA
CCI pivot below and the GCN250 row of its soil group. A map is written to the data folder
with a digest of what it is built from, and read back by the next run.

The pivot is the ESA CCI legend. Each class of another legend points to exactly one CCI
class, so each curve number is a published row of Jaafar et al. (2019, Scientific Data
6:145), never a mean. Sealed and built-up classes, water and snow point to nothing (0): the
sealed share has its own map, and GCN250 gives water and snow no curve number. Managed
meadows point to CCI 11, not to 130, which would make a meadow run off more than a field.

v2: data/variables/curve_number, impervious, infiltration_ratio, data/common/land_cover.py,
data/common/clients/ocsge.py and worldcover.py. The OCS GE archives, about 200 MB per
department, are kept in `<data root>/ocsge` and shared by the three variables.
"""

from __future__ import annotations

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

from . import france, http
from .lock import locked_of, reject_frozen_download
from .rasters import RasterLoaded, read_user_raster
from .source import Loaded, Request, UrlOptions, source, url_source

# -- the pivot -------------------------------------------------------------------------------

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
    """The curve number of each pixel, NODATA where its class or soil group gives none.

    `classes` holds an index into `labels` per pixel, or -1 where the cover has no data. A
    class that no table names is refused with its share of the area.
    """
    counts = np.bincount(classes[classes >= 0], minlength=len(labels))
    pivots = [pivot_of(label, crosswalk) for label in labels]
    unmatched = [i for i, pivot in enumerate(pivots) if pivot is None and counts[i] > 0]
    if unmatched:
        listed = ", ".join(
            f"{labels[i]} ({100 * counts[i] / counts.sum():.1f} %)"
            for i in sorted(unmatched, key=lambda i: -counts[i])
        )
        raise DataError(
            f"{section} sends the classes {listed} of the area to no ESA CCI class: add each "
            "one under classes, with 0 to leave it out",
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


# -- OCS GE and WorldCover -------------------------------------------------------------------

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
                where = f"code_cs IN ({', '.join(f'{chr(39)}{c}{chr(39)}' for c in covers)})"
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
            f"no French department meets the box {bbox} (EPSG:2154): OCS GE covers France only. "
            "Use another source",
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
                reject_frozen_download(
                    locked_of(call),
                    variable=variable,
                    source=source_name,
                    station_id=None,
                    detail=f"needs the archive {name}, which is not in the data cache",
                )
                url = f"https://data.geopf.fr/telechargement/download/OCSGE/{name}/{name}.7z"
                http.download(call, url, archive)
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
    """Write a one-band float32 GeoTIFF, nodata -1, through a part file."""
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
    shapes = list(shapes)
    grid = np.full((height, width), fill, dtype="float32")
    if shapes:
        grid = rasterize(
            shapes, out_shape=(height, width), transform=transform, fill=fill, dtype="float32"
        )
    return write_grid(target, grid, transform, "EPSG:2154", {EDITIONS_TAG: " ".join(editions)})


def editions_of(path: Path) -> str | None:
    """The OCS GE editions a map was built from, None for a map without the tag."""
    import rasterio

    with rasterio.open(path) as dataset:
        return dataset.tags().get(EDITIONS_TAG) or None


def worldcover_tiles(bbox) -> list[str]:
    """Names of the 3 degree tiles that meet `bbox` (lon/lat), such as N48W003."""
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
    version = WORLDCOVER_VERSIONS[year]
    return f"{WORLDCOVER_ORIGIN}/{version}/{year}/map/ESA_WorldCover_10m_{year}_{version}_{name}_Map.tif"


def worldcover_classes(call: Call, bbox, year: int):
    """The class of each 10 m pixel of `bbox` (EPSG:4326), 0 where none, and its transform."""
    import rasterio
    from rasterio.merge import merge

    paths = []
    for name in worldcover_tiles(bbox):
        url = worldcover_url(name, year)
        # the bucket has no tile over open sea, and says 404
        if http.get(call, url, headers={"Range": "bytes=0-0"}).status_code != 404:
            paths.append(f"/vsicurl/{http.resolve(call, url).url}")
    if not paths:
        raise DataError(
            f"WorldCover {year} has no tile over the box {bbox}. Use a box over land", code="E204"
        )
    datasets = [rasterio.open(p) for p in paths]
    try:
        classes, transform = merge(datasets, bounds=bbox, nodata=0)
    finally:
        for dataset in datasets:
            dataset.close()
    return classes[0], transform


# -- options ---------------------------------------------------------------------------------

_CRS_DOC = (
    "CRS to use for a raster that carries none of its own. Only a value written here is "
    "used: without it, a file with no CRS is refused."
)
_MASK = Field(
    None, description="Polygon file whose extent the map is built over. Default: watershed."
)
_REFRESH = Field(False, description="Build the map again instead of reading the cache.")
_CC_YEAR = Field(2021, description="Map read, 2020 (algorithm v100) or 2021 (v200).")


class _Entry(BaseModel):
    model_config = ConfigDict(extra="forbid")


class MapFile(_Entry):
    """A raster of the map, read as it is (GeoTIFF, ASC)."""

    source: Literal["file"] = "file"
    path: Path = Field(
        description="Raster file. Relative: project folder, workspace:<name> reads data/<variable>/<name>."
    )
    default_crs: str = Field("EPSG:2154", description=_CRS_DOC)


class MapUrl(UrlOptions):
    """A remote raster of the map, downloaded into the data cache."""

    model_config = ConfigDict(extra="forbid")
    source: Literal["url"] = "url"


class _FromCover(_Entry):
    """What every source that builds the curve number from a land cover reads."""

    hsg: Literal["A", "B", "C", "D"] | None = Field(
        None, description="Hydrologic soil group of the whole area. Write it or hsg_path."
    )
    hsg_path: Path | None = Field(
        None,
        description="HYSOGs250m raster, 1 to 4 for A to D, 11 to 14 read as D, else no data.",
    )
    classes: dict[str, int] = Field(
        default_factory=dict,
        description='Classes sent to another ESA CCI class than the crosswalk, as { "30" = 11 }. '
        "0 leaves a class out.",
    )
    mask_path: Path | None = _MASK
    force_refresh: bool = _REFRESH

    @field_validator("classes")
    @classmethod
    def _classes_point_to_the_pivot(cls, classes: dict[str, int]) -> dict[str, int]:
        unknown = {k: v for k, v in classes.items() if v != LEFT_OUT and v not in CCI_CURVE_NUMBERS}
        if unknown:
            raise ValueError(
                f"classes sends {unknown} to no ESA CCI class: write a code of the CCI legend, "
                "such as 10, 11, 60 or 130, or 0 to leave the class out."
            )
        return classes

    @model_validator(mode="after")
    def _one_soil_group(self) -> _FromCover:
        if (self.hsg is None) == (self.hsg_path is None):
            raise ValueError(
                "The curve number of a land cover depends on the hydrologic soil group: "
                f"write hsg, one of {', '.join(SOIL_GROUPS)}, or hsg_path, one of the two."
            )
        return self


class CurveNumberLandCover(_FromCover):
    """A land cover raster of a named legend, turned into the curve number."""

    source: Literal["land_cover"] = "land_cover"
    path: Path = Field(description="Land cover raster, one class code per pixel.")
    nomenclature: Literal["cci", "worldcover", "clc", "custom"] = Field(
        description="Legend of the raster. custom: classes sends every class to a CCI class."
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
    """[data.curve_number]: exactly one source."""

    sources: list[
        Annotated[
            MapFile | MapUrl | CurveNumberLandCover | CurveNumberWorldcover | CurveNumberOcsge,
            Field(discriminator="source"),
        ]
    ] = Field(min_length=1, max_length=1, description="Exactly one curve number source.")


class ImperviousOcsge(_Entry):
    """OCS GE of the IGN, its built and unbuilt sealed covers rasterized at 10 m."""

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
                f"ratios names {bad}, which start no OCS GE cover code: write keys such as "
                '"CS2.1.1.1", "CS2.2" or "CS".'
            )
        sealed = [k for k in ratios if k.startswith("CS1.1.1")]
        if sealed:
            raise ValueError(
                f"ratios names {sealed}, which hold only the sealed covers {list(SEALED_COVERS)}: "
                "they are left out of this map and run off whole through [data.impervious]."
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


# -- building a map --------------------------------------------------------------------------


def _box(request: Request, crs: str) -> tuple[float, float, float, float]:
    """The box of the request in `crs`, as the v2 `Extent.to_crs` gives it."""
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
        reject_frozen_download(
            locked_of(call),
            variable=variable,
            source=name,
            station_id=None,
            detail="is not in the data cache",
        )
        build(target)
    return RasterLoaded(variable=variable, rasters=(read_raster(target),), files=(target,))


def _no_host(spec: Any) -> tuple[str, ...]:
    """A cache hit needs no host. `http` checks the host of each real request."""
    return ()


def _user_file(variable: str):
    def read(spec: Any, request: Request, call: Call) -> RasterLoaded:
        return read_user_raster(variable, spec, call)

    return source(variable, "file", kind="files")(read), read


def _land_source(variable: str, name: str):
    return source(
        variable, name, hosts=_no_host, kind="files", period="refused", selectors=("extent",)
    )


curve_number_file, _read_curve_number = _user_file("curve_number")
impervious_file, _read_impervious = _user_file("impervious")
infiltration_ratio_file, _read_infiltration_ratio = _user_file("infiltration_ratio")


@_land_source("curve_number", "land_cover")
def curve_number_land_cover(spec: CurveNumberLandCover, request: Request, call: Call) -> Loaded:
    """The curve number of the user's land cover raster over the box of the request."""
    import rasterio
    from rasterio.warp import transform_bounds
    from rasterio.windows import from_bounds

    bbox = _box(request, "EPSG:4326")
    path = (spec.path if spec.path.is_absolute() else call.data_root / spec.path).resolve()
    digest = _digest(bbox, str(path), spec.nomenclature, spec.hsg, spec.classes,
                     hsg_path=_hsg_path(spec, call))  # fmt: skip
    target = request.folder / f"curve_number_land_cover_{digest}.tif"

    def covers():
        with rasterio.open(str(path)) as src:
            crs = str(src.crs) if src.crs else spec.default_crs
            window = from_bounds(*transform_bounds("EPSG:4326", crs, *bbox), src.transform)
            window = window.round_offsets().round_lengths()
            values = src.read(1, window=window, boundless=True, fill_value=src.nodata or 0)
            transform, nodata = src.window_transform(window), src.nodata
        classes, labels = coded(values, nodata)
        return classes, labels, transform, crs

    return _curve_with_crs("land_cover", spec, call, target, covers)


def _curve_with_crs(name, spec, call, target, covers) -> Loaded:
    hsg_path = _hsg_path(spec, call)

    def build(path: Path) -> None:
        classes, labels, transform, crs = covers()
        groups = soil_groups(classes.shape, transform, crs, hsg=spec.hsg, hsg_path=hsg_path)
        legend = spec.nomenclature if name == "land_cover" else name
        grid = curve_number_grid(
            classes, labels, crosswalk_of(legend, spec.classes), groups,
            section="[data.curve_number]",
        )  # fmt: skip
        write_grid(path, grid, transform, crs)

    return _answer("curve_number", name, target, call, build, spec.force_refresh)


@_land_source("curve_number", "worldcover")
def curve_number_worldcover(spec: CurveNumberWorldcover, request: Request, call: Call) -> Loaded:
    """The curve number of ESA WorldCover over the box of the request."""
    bbox = _box(request, "EPSG:4326")
    digest = _digest(bbox, spec.year, spec.hsg, spec.classes, hsg_path=_hsg_path(spec, call))
    target = request.folder / f"curve_number_worldcover_{spec.year}_{digest}.tif"

    def covers():
        values, transform = worldcover_classes(call, bbox, spec.year)
        classes, labels = coded(values, 0)
        return classes, labels, transform, "EPSG:4326"

    return _curve_with_crs("worldcover", spec, call, target, covers)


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
        return classes, labels, transform, "EPSG:2154"

    hsg_path = _hsg_path(spec, call)

    def build(path: Path) -> None:
        classes, labels, transform, crs = covers()
        groups = soil_groups(classes.shape, transform, crs, hsg=spec.hsg, hsg_path=hsg_path)
        grid = curve_number_grid(
            classes, labels, crosswalk_of("ocsge", spec.classes), groups,
            section="[data.curve_number]",
        )  # fmt: skip
        write_grid(path, grid, transform, crs, {EDITIONS_TAG: " ".join(editions)})

    return _answer("curve_number", "ocsge", target, call, build, spec.force_refresh)


@_land_source("impervious", "ocsge")
def impervious_ocsge(spec: ImperviousOcsge, request: Request, call: Call) -> Loaded:
    """The sealed share of OCS GE: 1 on a sealed pixel, 0 elsewhere, at 10 m."""
    import pandas as pd

    bbox = _box(request, "EPSG:2154")
    digest = hashlib.sha256(repr((bbox, spec.year)).encode()).hexdigest()[:12]
    target = request.folder / f"impervious_ocsge_{spec.year}_{digest}.tif"

    def build(path: Path) -> None:
        archives, editions = department_archives(call, bbox, spec.year, "impervious", "ocsge")
        sealed = pd.concat([cover_polygons(a, bbox, SEALED_COVERS) for a in archives])
        burn_map(path, bbox, ((g, 1.0) for g in sealed.geometry), fill=0.0, editions=editions)

    return _answer("impervious", "ocsge", target, call, build, spec.force_refresh)


@_land_source("impervious", "worldcover")
def impervious_worldcover(spec: ImperviousWorldcover, request: Request, call: Call) -> Loaded:
    """The sealed share of WorldCover: its built-up class is 1, every other class 0."""
    bbox = _box(request, "EPSG:4326")
    digest = hashlib.sha256(repr((bbox, spec.year)).encode()).hexdigest()[:12]
    target = request.folder / f"impervious_worldcover_{spec.year}_{digest}.tif"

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
    table = json.dumps(spec.ratios, sort_keys=True)
    digest = hashlib.sha256(repr((bbox, spec.year, table)).encode()).hexdigest()[:12]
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
                f"[data.infiltration_ratio] ratios gives no value to the OCS GE covers {listed} "
                'of the area: add a key for each, or "CS" for every cover left',
                code="E209",
            )
        shapes = zip(covers.geometry, values.astype(float), strict=True)
        burn_map(path, bbox, shapes, fill=-1.0, editions=editions)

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
