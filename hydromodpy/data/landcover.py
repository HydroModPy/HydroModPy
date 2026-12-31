"""Land cover maps: curve number, sealed share and infiltration ratio.

A `file` or `url` entry is a raster read as it is. The other entries build the map from a land
cover: `land_cover` reads a raster of a named legend, `worldcover` the ESA WorldCover 10 m
tiles, `ocsge` the OCS GE cover polygons. A curve number goes through the ESA CCI pivot
below and the GCN250 row of its soil group: each class of another legend points to exactly
one CCI class, so each curve number is a published row of Jaafar et al. (2019, Scientific
Data 6:145), never a mean. Sealed, built-up, water and snow classes point to nothing (0):
the sealed share has its own map. A built map is written under a digest of what it is built
from, and read back by the next run. The OCS GE archives are kept in `<data root>/downloads/ocsge`.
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
from typing import Annotated, Any, ClassVar, Literal

import numpy as np
from pydantic import Field, field_validator, model_validator

from hydromodpy.call import Call, OutOfBounds, require_path
from hydromodpy.errors import ConfigError, DataError, NotFoundError
from hydromodpy.io import sha256_file
from hydromodpy.options import Options, expert, needs_one, user
from hydromodpy.terrain.dem import read_raster
from hydromodpy.units import Length

from . import cache, france, http
from .archives import unpack_flat
from .lock import key_of, locked_of, reject_frozen
from .rasters import RasterLoaded, read_user_raster
from .source import (
    CrsOptions,
    DataSection,
    Loaded,
    MaskedOptions,
    RefreshOptions,
    Request,
    UrlOptions,
    source,
    url_source,
)

# %% constants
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
"""ESA CCI class to its GCN250 curve numbers for soil groups A to D (AMC II, Ia = 0.2 S). The
key `curve_number_table` names a CSV file that replaces it."""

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


# %% land cover classes and curve numbers
def pivot_of(code: str, crosswalk: dict[str, int]) -> int | None:
    """The CCI class of `code`. OCS GE codes nest, so the longest key that starts it wins.

    Parameters
    ----------
    code : str
        Class code of the land cover legend. Set in `data.landcover.curve_number_grid`.
    crosswalk : dict[str, int]
        Legend code to CCI class, from `data.landcover.crosswalk_of`.

    Returns
    -------
    int | None
        CCI class, 0 for a class left out, None when the code has no entry.
    """
    if code in crosswalk:
        return crosswalk[code]
    if not code.startswith("CS"):
        return None
    keys = [k for k in crosswalk if k.startswith("CS") and code.startswith(k)]
    return crosswalk[max(keys, key=len)] if keys else None


def crosswalk_of(nomenclature: str, classes: dict[str, int]) -> dict[str, int]:
    """The crosswalk of `nomenclature` with the rows of the section written over it.

    Parameters
    ----------
    nomenclature : str
        Legend of the land cover, a key of `CROSSWALKS`. Any other name starts empty.
    classes : dict[str, int]
        Rows that override the built-in ones, from the `classes` key of `[data.curve_number]`.

    Returns
    -------
    dict[str, int]
        Legend code to CCI class.
    """
    return {**CROSSWALKS.get(nomenclature, {}), **classes}


def coded(values: np.ndarray, nodata: Any) -> tuple[np.ndarray, list[str]]:
    """The pixels of a class grid as indices into their distinct codes, -1 at nodata.

    Parameters
    ----------
    values : np.ndarray
        Class grid of a land cover. From `data.landcover.worldcover_classes` or set in
        `data.landcover.curve_number_land_cover.covers`.
    nodata : Any
        Value of the cells without class, None when every cell is valid.

    Returns
    -------
    classes : np.ndarray
        Index of each pixel in the codes, -1 at no-data.
    labels : list[str]
        Distinct codes as text.
    """
    valid = np.ones(values.shape, dtype=bool) if nodata is None else values != nodata
    codes, inverse = np.unique(values[valid], return_inverse=True)
    classes = np.full(values.shape, -1, dtype=np.int64)
    classes[valid] = inverse
    return classes, [str(int(code)) for code in codes]


def soil_groups(
    shape, transform, crs: str, *, hsg: str | None, hsg_path: Path | None, drained: bool = False
):
    """The column (0 for A to 3 for D) of each pixel of a grid, -1 where the group is unknown.

    A dual group of HYSOGs (A/D to D/D) is D, or its first letter when the soils are `drained`.

    Parameters
    ----------
    shape : tuple[int, int]
        Rows and columns of the grid. Set in `data.landcover._curve_map.build`.
    transform : Affine
        Affine transform of the grid. Set in `data.landcover._curve_map.build`.
    crs : str
        CRS of the grid. Set in `data.landcover._curve_map.build`.
    hsg : str | None
        One soil group, A to D, for every pixel, None to read the raster.
    hsg_path : Path | None
        HYSOGs250m raster, read when `hsg` is None.
    drained : bool, optional
        True to read a dual group (A/D to D/D) as its first letter instead of D. Set in
        `data.landcover._curve_map.build`.

    Returns
    -------
    np.ndarray
        Column of each pixel, 0 (group A) to 3 (group D), -1 where unknown.
    """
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
    if drained:  # 11 to 14 are A/D, B/D, C/D and D/D, in the order of the four columns
        table[[11, 12, 13, 14]] = [0, 1, 2, 3]
    return table[codes]


def curve_numbers_of(path: Path | None) -> dict[int, tuple[float, float, float, float] | None]:
    """The curve number of each CCI class and soil group: the built-in table, or a CSV file.

    The file holds the columns cci, A, B, C, D. It replaces the whole table. A row with four
    empty cells gives a class no curve number, as water or snow.

    Parameters
    ----------
    path : Path | None
        CSV file with the columns cci, A, B, C, D, None for the built-in table.

    Returns
    -------
    dict[int, tuple[float, float, float, float] | None]
        Curve numbers of each CCI class for groups A to D, None for a class without one.

    Raises
    ------
    DataError
        When a column is missing or a row cannot be read.
    """
    if path is None:
        return CCI_CURVE_NUMBERS
    import pandas as pd

    frame = pd.read_csv(path, comment="#")
    columns = ["cci", *SOIL_GROUPS]
    missing = [c for c in columns if c not in frame.columns]
    if missing:
        raise DataError(
            f"the curve number table {path} lacks the columns {missing}: write {', '.join(columns)}",
            code="E201",
        )
    frame = frame[columns].apply(pd.to_numeric, errors="coerce")
    table: dict[int, tuple[float, float, float, float] | None] = {}
    for cci, *numbers in frame.itertuples(index=False):
        empty = all(math.isnan(n) for n in numbers)
        if (
            math.isnan(cci)
            or int(cci) in table
            or not (empty or all(0 < n <= 100 for n in numbers))
        ):
            raise DataError(
                f"the curve number table {path} has a row that cannot be read (cci {cci}): one "
                "row per class, four numbers above 0 up to 100, or four empty cells",
                code="E201",
            )
        table[int(cci)] = None if empty else tuple(numbers)
    return table


def curve_number_grid(
    classes, labels, crosswalk, groups, *, section: str, curve_numbers: dict = CCI_CURVE_NUMBERS
) -> np.ndarray:
    """The curve number of each pixel, NODATA where its class or soil group gives none.

    Parameters
    ----------
    classes : np.ndarray
        Class index of each pixel, -1 at no-data. Set in `data.landcover._curve_map.build`.
    labels : list[str]
        Legend code of each class index. Set in `data.landcover._curve_map.build`.
    crosswalk : dict[str, int]
        Legend code to CCI class, from `data.landcover.crosswalk_of`.
    groups : np.ndarray
        Soil group column of each pixel, from `data.landcover.soil_groups`.
    section : str
        Table name written in the refusals.
    curve_numbers : dict, optional
        Curve numbers by CCI class, from `data.landcover.curve_numbers_of`.

    Returns
    -------
    np.ndarray
        Curve number of each pixel, float32, -1 where class or soil group gives none.

    Raises
    ------
    DataError
        When a class of the area has no CCI class or no row in the table.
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
            f"{section} sends the classes {listed} of the area to no ESA CCI class: add each under classes",
            code="E209",
        )
    absent = sorted(
        {p for i, p in enumerate(pivots) if counts[i] > 0 and p != LEFT_OUT} - set(curve_numbers)
    )
    if absent:
        raise DataError(
            f"{section} sends classes of the area to the CCI classes {absent}, which the curve "
            "number table lacks: add their rows, or change classes",
            code="E209",
        )
    table = np.full((len(labels) + 1, len(SOIL_GROUPS)), NODATA, dtype=np.float32)
    for i, pivot in enumerate(pivots):
        rows = None if pivot in (None, LEFT_OUT) else curve_numbers.get(pivot)
        if rows is not None:
            table[i, :] = rows
    grid = table[np.where(classes >= 0, classes, len(labels)), np.clip(groups, 0, None)]
    return np.where(groups >= 0, grid, NODATA).astype(np.float32)


def ratio_of(code: str, ratios: dict[str, float]) -> float | None:
    """The ratio of cover `code`: the longest key that starts it, None when no key does.

    Parameters
    ----------
    code : str
        Cover code of the OCS GE.
    ratios : dict[str, float]
        Ratio by cover code or start of code, from `[data.infiltration_ratio]`.

    Returns
    -------
    float | None
        Ratio of the longest key that starts the code, None when none does.
    """
    keys = [key for key in ratios if code.startswith(key)]
    return ratios[max(keys, key=len)] if keys else None


# %% the OCS GE archives
SEALED_COVERS = ("CS1.1.1.1", "CS1.1.1.2")
EDITIONS_TAG = "ocsge_editions"
WORLDCOVER_VERSIONS = {2020: "v100", 2021: "v200"}
TILE_DEGREES = 3
BUILT_UP_CLASS = 50


def ocsge_editions(listing: str, code: str) -> dict[int, str]:
    """The OCS GE 2.0 editions of department `code` in the listing page, year to package.

    Parameters
    ----------
    listing : str
        Text of the listing page of the download service.
    code : str
        Department code. Set in `data.landcover.department_archives`.

    Returns
    -------
    dict[int, str]
        Package name of each year.
    """
    pattern = re.compile(rf"<title>(OCS-GE_2-0__GPKG_LAMB93_D{code}_(\d{{4}})-\d\d-\d\d)</title>")
    return {int(year): name for name, year in pattern.findall(listing)}


def ocsge_edition(listing: str, code: str, year: int | None) -> str:
    """The package of the latest edition of `code` not after `year`, or the latest.

    Parameters
    ----------
    listing : str
        Text of the listing page of the download service.
    code : str
        Department code. Set in `data.landcover.department_archives`.
    year : int | None
        Latest year accepted, None for the latest edition.

    Returns
    -------
    str
        Name of the package.

    Raises
    ------
    DataError
        When no edition exists up to this year.
    """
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
    """The OCS GE editions a built map carries in its `ocsge_editions` tag, None when it has none.

    Parameters
    ----------
    path : Path
        Built map. Set in `data.landcover._land_source.wrap.run`.

    Returns
    -------
    str | None
        OCS GE package names of the tag, None without tag.
    """
    import rasterio

    with rasterio.open(str(path)) as dataset:
        return dataset.tags().get(EDITIONS_TAG) or None


def cover_polygons(archive: Path, bbox, covers=None):
    """The cover polygons of an archive inside `bbox`, EPSG:2154, with their `code_cs`.

    Parameters
    ----------
    archive : Path
        OCS GE archive of one department, from `data.landcover.department_archives`.
    bbox : tuple
        Box (xmin, ymin, xmax, ymax) in EPSG:2154.
    covers : tuple[str, ...] or None, optional
        Cover codes kept, None keeps all.

    Returns
    -------
    GeoDataFrame
        Polygons with their `code_cs`, in EPSG:2154.

    Raises
    ------
    DataError
        When the archive holds no cover layer.
    """
    import geopandas as gpd

    with tempfile.TemporaryDirectory(dir=archive.parent) as scratch:
        layers = unpack_flat(archive, Path(scratch), "/OCCUPATION_SOL.gpkg")
        if not layers:
            raise DataError(f"{archive.name} holds no OCCUPATION_SOL layer", code="E204")
        where = None
        if covers is not None:
            where = f"code_cs IN ({', '.join(chr(39) + c + chr(39) for c in covers)})"
        frame = gpd.read_file(layers[0], bbox=bbox, where=where, columns=["code_cs"])
    return frame.to_crs("EPSG:2154") if frame.crs is not None else frame.set_crs("EPSG:2154")


def department_archives(call: Call, bbox, year: int | None, variable: str, source_name: str):
    """The archive of each department `bbox` meets, downloaded once, and its edition name.

    Parameters
    ----------
    call : Call
        Bounds, lock, data root and stop flag of the run.
    bbox : tuple
        Box (xmin, ymin, xmax, ymax) in EPSG:2154.
    year : int | None
        Latest edition accepted, None for the latest.
    variable : str
        Kind of data, used in the refusal of a frozen run.
    source_name : str
        Source name, used in the refusal of a frozen run.

    Returns
    -------
    tuple
        List of archive paths and list of their edition names.

    Raises
    ------
    DataError
        When no French department meets the box.
    """
    from filelock import FileLock

    codes = france.departments_in_bbox(bbox)
    if not codes:
        raise DataError(
            f"no French department meets the box {tuple(round(v) for v in bbox)}. "
            "Use a source that covers the area, or a file",
            code="E207",
        )
    folder = call.downloads / "ocsge"
    folder.mkdir(parents=True, exist_ok=True)
    archives, editions = [], []
    server = http.network_of(call).addresses.geoplateforme_downloads
    for code in codes:
        listing = http.get(call, f"{server}/resource/OCSGE?zone=D{code}").text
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
                    f"{server}/download/OCSGE/{name}/{name}.7z",
                    archive,
                )
        archives.append(archive)
    return archives, editions


# %% drawing a map
def ocsge_grid(bbox, pixel: float | None = None):
    """The grid of `bbox` (EPSG:2154) at `pixel` metres: its transform, height and width.

    Parameters
    ----------
    bbox : tuple
        Box (xmin, ymin, xmax, ymax) in EPSG:2154.
    pixel : float | None, optional
        Pixel size in m, the default of the `pixel` option when None.

    Returns
    -------
    tuple
        Affine transform, height and width, the origin snapped to a multiple of the pixel.
    """
    from rasterio.transform import from_origin

    pixel = _OcsgePixel.model_fields["pixel"].default if pixel is None else pixel
    xmin = np.floor(bbox[0] / pixel) * pixel
    ymax = np.ceil(bbox[3] / pixel) * pixel
    width = int(np.ceil((bbox[2] - xmin) / pixel))
    height = int(np.ceil((ymax - bbox[1]) / pixel))
    return from_origin(xmin, ymax, pixel, pixel), height, width


def write_grid(target: Path, grid, transform, crs: str, tags: dict | None = None) -> Path:
    """Write one float32 band with its tags through a part file, and return `target`.

    Parameters
    ----------
    target : Path
        GeoTIFF to write.
    grid : np.ndarray
        Values, (rows, columns).
    transform : Affine
        Affine transform of the grid.
    crs : str
        CRS of the grid.
    tags : dict | None, optional
        Tags written in the file, None for none. Set in `data.landcover._curve_map.build` or
        `data.landcover.burn_map`.

    Returns
    -------
    Path
        `target`.
    """
    import rasterio

    part = target.with_name(f".{target.name}.{os.getpid()}.part")
    with rasterio.open(
        part, "w", driver="GTiff", width=grid.shape[1], height=grid.shape[0], count=1,
        dtype="float32", crs=crs, transform=transform, nodata=NODATA, compress="deflate",
    ) as out:  # fmt: skip
        out.write(grid.astype("float32"), 1)
        if tags:
            out.update_tags(**tags)
    part.replace(target)
    return target


def burn_map(
    target: Path, bbox, shapes, *, fill: float, editions: list[str], pixel: float | None = None
) -> Path:
    """Burn `(geometry, value)` pairs on the grid of `bbox` (EPSG:2154) at `pixel` metres.

    Parameters
    ----------
    target : Path
        GeoTIFF to write.
    bbox : tuple
        Box (xmin, ymin, xmax, ymax) in EPSG:2154.
    shapes : iterable
        Pairs (geometry, value) in EPSG:2154. Set in `data.landcover.impervious_ocsge.build` or
        `data.landcover.infiltration_ratio_ocsge.build`.
    fill : float
        Value of the pixels outside every geometry.
    editions : list[str]
        OCS GE package names written in the tag, from `data.landcover.department_archives`.
    pixel : float | None, optional
        Pixel size in m, the default of the `pixel` option when None.

    Returns
    -------
    Path
        `target`.
    """
    from rasterio.features import rasterize

    transform, height, width = ocsge_grid(bbox, pixel)
    grid = np.full((height, width), fill, dtype="float32")
    shapes = list(shapes)
    if shapes:
        grid = rasterize(
            shapes, out_shape=(height, width), transform=transform, fill=fill, dtype="float32"
        )
    return write_grid(target, grid, transform, "EPSG:2154", {EDITIONS_TAG: " ".join(editions)})


# %% the WorldCover tiles
def worldcover_tiles(bbox) -> list[str]:
    """The names of the 3x3 degree WorldCover tiles that meet `bbox` (lon/lat).

    Parameters
    ----------
    bbox : tuple
        Box (lon min, lat min, lon max, lat max) in degrees.

    Returns
    -------
    list[str]
        Tile names such as N48W003.
    """
    names = []
    lat0 = math.floor(bbox[1] / TILE_DEGREES) * TILE_DEGREES
    lon0 = math.floor(bbox[0] / TILE_DEGREES) * TILE_DEGREES
    for lat in range(lat0, math.ceil(bbox[3] / TILE_DEGREES) * TILE_DEGREES, TILE_DEGREES):
        for lon in range(lon0, math.ceil(bbox[2] / TILE_DEGREES) * TILE_DEGREES, TILE_DEGREES):
            names.append(
                f"{'N' if lat >= 0 else 'S'}{abs(lat):02d}{'E' if lon >= 0 else 'W'}{abs(lon):03d}"
            )
    return names


def worldcover_url(name: str, year: int, server: str | None = None) -> str:
    """The URL of one WorldCover map tile of `year` in the store `server`.

    Parameters
    ----------
    name : str
        Tile name, from `data.landcover.worldcover_tiles`.
    year : int
        Year of the map, 2020 or 2021.
    server : str | None, optional
        Address of the store, the default service address when None.

    Returns
    -------
    str
        URL of the map tile.
    """
    server = http.ServiceAddresses().worldcover if server is None else server
    version = WORLDCOVER_VERSIONS[year]
    return f"{server}/{version}/{year}/map/ESA_WorldCover_10m_{year}_{version}_{name}_Map.tif"


def worldcover_classes(call: Call, bbox, year: int):
    """The class of each 10 m pixel of `bbox` (EPSG:4326), 0 where none, and its transform.

    Parameters
    ----------
    call : Call
        Bounds, lock, data root and stop flag of the run.
    bbox : tuple
        Box (xmin, ymin, xmax, ymax) in EPSG:4326.
    year : int
        Year of the map, 2020 or 2021.

    Returns
    -------
    tuple
        Class grid, 0 where there is none, and its affine transform.

    Raises
    ------
    DataError
        When a tile cannot be read or no tile covers the box.
    """
    import rasterio
    from rasterio.errors import RasterioIOError
    from rasterio.merge import merge

    paths = []
    server = http.network_of(call).addresses.worldcover
    for name in worldcover_tiles(bbox):
        url = f"/vsicurl/{http.resolve(call, worldcover_url(name, year, server)).url}"
        try:
            paths.append(rasterio.open(url))
        except RasterioIOError as error:
            # the bucket answers 404 over open sea, where there is no tile: that one is skipped
            if "404" not in str(error):
                raise DataError(
                    f"WorldCover tile {name} of {server} could not be read: {error}. "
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


# %% options
_CC_YEAR = Field(2021, description="WorldCover map read, of 2020 (v100) or of 2021 (v200).")
_OCSGE_YEAR = Field(
    ge=2000,
    le=2100,
    examples=[2021],
    description="The latest edition of the OCS GE up to this year is read.",
)


class _OcsgePixel(Options):
    """Shared by the maps drawn from the OCS GE polygons."""

    pixel: Length = expert(
        10.0,
        ge=1,
        le=1000,
        description="Pixel size of the map drawn from the OCS GE polygons. A smaller pixel keeps "
        "narrow covers and takes more memory.",
    )


class MapFile(CrsOptions):
    """A raster of the user, read as it is."""

    source: Literal["file"] = "file"
    path: Path = Field(
        examples=["data:maps/cover.tif"],
        description="Raster file, relative to the project file, or data:<path>.",
    )


class MapUrl(UrlOptions, CrsOptions):
    """A raster at a URL, downloaded once into the data cache."""

    source: Literal["url"] = "url"


class _FromCover(MaskedOptions, RefreshOptions):
    """What every source that builds the curve number from a land cover reads."""

    choices = ({"hsg": (), "hsg_path": ()},)
    ties = (needs_one(None, "hsg", "hsg_path", why="the curve number needs a soil group"),)

    hsg: Literal["A", "B", "C", "D"] | None = user(
        None,
        unset="hsg_path gives the groups",
        examples=["C"],
        description="Hydrologic soil group of the whole area, A (sandy) to D (clayey).",
    )
    hsg_path: Path | None = user(
        None,
        unset="hsg holds for the whole area",
        examples=["data:soil/hysogs.tif"],
        description="HYSOGs250m raster of soil groups: codes 1 to 4 are A to D, 11 to 14 the "
        "dual groups, no-data unknown.",
    )
    dual_soil_groups: Literal["undrained", "drained"] = expert(
        "undrained",
        description="How a dual group of HYSOGs (A/D, B/D, C/D) is read: D in its natural wet "
        "state, or A, B, C when these soils are drained.",
    )
    classes: dict[str, int] = expert(
        default_factory=dict,
        examples=[{"30": 11}],
        description="Classes of the land cover sent to another CCI class than the built-in "
        "correspondence. 0 leaves a class out.",
    )
    curve_number_table: Path | None = expert(
        None,
        unset="the GCN250 table (Jaafar et al. 2019)",
        examples=["data:soil/curve_numbers.csv"],
        description="CSV file of curve numbers, columns cci, A, B, C, D, that replaces the whole "
        "built-in table.",
    )

    @model_validator(mode="after")
    def _classes_point_to_the_pivot(self) -> _FromCover:
        """classes sends a code to 0 or to an ESA CCI class of the curve number table."""
        if self.curve_number_table is not None:
            return self  # the classes are those of the file, checked when the map is built
        unknown = {
            k: v for k, v in self.classes.items() if v != LEFT_OUT and v not in CCI_CURVE_NUMBERS
        }
        if unknown:
            raise ValueError(
                f"classes sends {unknown} to no ESA CCI class: write a CCI code, or 0 to leave it out"
            )
        return self


class CurveNumberLandCover(_FromCover, CrsOptions):
    """A land cover raster of the user, read through its legend `nomenclature`."""

    source: Literal["land_cover"] = "land_cover"
    path: Path = Field(
        examples=["data:maps/land_cover.tif"],
        description="Land cover raster, one class code per pixel.",
    )
    nomenclature: Literal["cci", "worldcover", "clc", "custom"] = Field(
        examples=["clc"],
        description="Legend of the raster. With custom, classes maps every class.",
    )


class CurveNumberWorldcover(_FromCover):
    """ESA WorldCover, its classes sent to the ESA CCI pivot, 10 m."""

    source: Literal["worldcover"] = "worldcover"
    year: Literal[2020, 2021] = _CC_YEAR


class CurveNumberOcsge(_FromCover, _OcsgePixel):
    """OCS GE of the IGN, its covers sent to the ESA CCI pivot, France."""

    source: Literal["ocsge"] = "ocsge"
    year: int = _OCSGE_YEAR


class CurveNumberData(DataSection):
    """[data.curve_number]: exactly one source of the curve number."""

    variable: ClassVar[str] = "curve_number"
    sources: list[
        Annotated[
            MapFile | MapUrl | CurveNumberLandCover | CurveNumberWorldcover | CurveNumberOcsge,
            Field(discriminator="source"),
        ]
    ] = Field(
        min_length=1,
        max_length=1,
        examples=[[{"source": "worldcover", "hsg": "C"}]],
        description="The one source of the curve number map.",
    )


class ImperviousOcsge(MaskedOptions, RefreshOptions, _OcsgePixel):
    """OCS GE of the IGN, its sealed covers drawn on a grid."""

    source: Literal["ocsge"] = "ocsge"
    year: int = _OCSGE_YEAR


class ImperviousWorldcover(MaskedOptions, RefreshOptions):
    """ESA WorldCover, its built-up class read as sealed, 10 m."""

    source: Literal["worldcover"] = "worldcover"
    year: Literal[2020, 2021] = _CC_YEAR


class ImperviousData(DataSection):
    """[data.impervious]: exactly one source of the sealed share, 0 to 1 per pixel."""

    variable: ClassVar[str] = "impervious"
    sources: list[
        Annotated[
            MapFile | MapUrl | ImperviousOcsge | ImperviousWorldcover, Field(discriminator="source")
        ]
    ] = Field(
        min_length=1,
        max_length=1,
        examples=[[{"source": "worldcover"}]],
        description="The one source of the sealed share map.",
    )


COVER_KEY = re.compile(r"^CS(\d+(\.\d+)*)?$")


class InfiltrationRatioOcsge(MaskedOptions, RefreshOptions, _OcsgePixel):
    """OCS GE of the IGN, each cover given the ratio the section writes for it."""

    source: Literal["ocsge"] = "ocsge"
    year: int = _OCSGE_YEAR
    ratios: dict[str, float] = Field(
        min_length=1,
        examples=[{"CS2": 0.9, "CS1": 0.3}],
        description="Ratio, 0 to 1, of each OCS GE cover by its code or the start of one. The "
        'longest key that starts a code wins, "CS" gives every cover left.',
    )

    @field_validator("ratios")
    @classmethod
    def _ratios_name_covers_between_0_and_1(cls, ratios: dict[str, float]) -> dict[str, float]:
        """ratios names OCS GE covers, never a sealed one, each with a share from 0 to 1."""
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


class InfiltrationRatioData(DataSection):
    """[data.infiltration_ratio]: exactly one source of the ratio, 0 to 1 per pixel."""

    variable: ClassVar[str] = "infiltration_ratio"
    sources: list[
        Annotated[MapFile | MapUrl | InfiltrationRatioOcsge, Field(discriminator="source")]
    ] = Field(
        min_length=1,
        max_length=1,
        examples=[[{"source": "ocsge", "year": 2021, "ratios": {"CS": 0.8}}]],
        description="The one source of the infiltration ratio map.",
    )


# %% the cached map of a source
def _box(request: Request, crs: str) -> tuple[float, float, float, float]:
    """The box of the request in `crs`.

    Parameters
    ----------
    request : Request
        Request with its box and CRS.
    crs : str
        CRS wanted.

    Returns
    -------
    xmin : float
        West edge in `crs`.
    ymin : float
        South edge in `crs`.
    xmax : float
        East edge in `crs`.
    ymax : float
        North edge in `crs`.

    Raises
    ------
    DataError
        When the request carries no box.
    """
    if request.bbox is None:
        raise DataError(
            f"{request.variable} builds a map over the box of the watershed, and the request "
            "carries none. Run it from a project, or set mask",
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
    """The absolute, bounds-checked path of the HYSOGs raster of the entry, or None.

    Parameters
    ----------
    spec : Any
        Curve number entry, with `hsg_path`.
    call : Call
        Run context that gives the root and the bounds.

    Returns
    -------
    Path | None
        Absolute path of the raster, None when the entry has none.

    Raises
    ------
    ConfigError
        When the path is out of bounds.
    """
    if spec.hsg_path is None:
        return None
    path = spec.hsg_path if spec.hsg_path.is_absolute() else call.root / spec.hsg_path
    try:
        require_path(call.bounds, path, "curve_number hsg_path")
    except OutOfBounds as error:
        raise ConfigError(str(error), code="E107") from error
    return path


def _digest(*parts: Any, hsg_path: Path | None = None) -> str:
    """A short digest of what a map is built from, the soil group file by size and date.

    Parameters
    ----------
    *parts : Any
        Values the map is built from, hashed through their repr.
    hsg_path : Path | None, optional
        Soil group file, hashed by path, size and date, None for none.

    Returns
    -------
    str
        First 12 hexadecimal digits of the SHA-256.
    """
    stamp = None
    if hsg_path is not None and hsg_path.exists():
        stat = hsg_path.stat()
        stamp = (str(hsg_path), stat.st_size, int(stat.st_mtime))
    text = json.dumps([*(repr(p) for p in parts), stamp], sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def _changed(spec: Any, *keys: str) -> list:
    """The keys of an entry that are not at their default. They go in the name of a built map.

    Parameters
    ----------
    spec : Any
        Source entry.
    *keys : str
        Field names to look at.

    Returns
    -------
    list
        Pairs (key, value) of the keys that differ from their default.
    """
    fields = type(spec).model_fields
    return [
        (key, getattr(spec, key))
        for key in keys
        if getattr(spec, key) != fields[key].get_default(call_default_factory=True)
    ]


def _cover_digest(spec: Any, call: Call, *parts: Any) -> str:
    """The digest of a curve number map: its cover `parts`, its soil groups and its table.

    Parameters
    ----------
    spec : Any
        Curve number entry built from a land cover.
    call : Call
        Run context that gives the root and the bounds.
    *parts : Any
        Values that describe the land cover.

    Returns
    -------
    str
        Short digest.
    """
    table = spec.curve_number_table
    extra = _changed(spec, "dual_soil_groups")
    if table is not None:
        extra.append(("curve_number_table", sha256_file(table)))
    return _digest(*parts, spec.hsg, spec.classes, *extra, hsg_path=_hsg_path(spec, call))


def _answer(variable: str, name: str, target: Path, call: Call, build, force: bool) -> Loaded:
    """The map at `target`, built by `build(target)` when it is not there. Frozen: not built.

    Parameters
    ----------
    variable : str
        Kind of data.
    name : str
        Source name.
    target : Path
        Map file in the cache folder.
    call : Call
        Run context that gives the lock.
    build : Callable
        Function that writes the map at the path it is given.
    force : bool
        True to build again, from the `refresh` option.

    Returns
    -------
    Loaded
        The map read as a raster, with its file.
    """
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

    Parameters
    ----------
    variable : str
        Kind of data.
    name : str
        Source name.
    target : Path
        Built map. Set in `data.landcover._land_source.wrap.run`.
    call : Call
        Run context that gives the lock and the data root.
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


# %% source: file
def _user_file(variable: str):
    """The `file` source of one raster variable, and the read behind its `url` source.

    Parameters
    ----------
    variable : str
        Kind of data of the raster source.

    Returns
    -------
    tuple
        The registered `file` source and the plain read function behind the `url` source.
    """

    def read(spec: Any, request: Request, call: Call) -> RasterLoaded:
        """Read the raster of the file entry as a user raster.

        Parameters
        ----------
        spec : Any
            Source entry of the raster, a file or a URL already downloaded.
        request : Request
            Variable, cache folder, box, CRS, mask and period asked.
        call : Call
            Run context that gives the root.

        Returns
        -------
        RasterLoaded
            One raster with the digest of its file.
        """
        return read_user_raster(variable, spec, call)

    return source(variable, "file", kind="files")(read), read


LICENCE = {"ocsge": "etalab-2.0", "worldcover": "CC-BY-4.0"}
"""The SPDX licence each downloading provider states; `land_cover` reads a local file and states none."""


def _land_source(variable: str, name: str):
    """The decorator of one land cover source that builds its map from a cover.

    Parameters
    ----------
    variable : str
        Kind of data.
    name : str
        Source name, which also gives the licence.

    Returns
    -------
    Callable
        Decorator of a source that builds its map from a land cover.
    """
    sealing = source(
        variable,
        name,
        kind="files",
        period="refused",
        selectors=("extent",),
        license=LICENCE.get(name),
    )

    def wrap(fn):
        """Register one map builder as a source.

        Parameters
        ----------
        fn : Callable
            Source function `fn(spec, request, call)`.

        Returns
        -------
        Callable
            Wrapped source function.
        """
        sealed = sealing(fn)

        @functools.wraps(fn)
        def run(spec: Any, request: Request, call: Call) -> Loaded:
            """Run the source and version its sidecar with the OCS GE editions.

            Parameters
            ----------
            spec : Any
                Source entry of the map.
            request : Request
                Variable, cache folder, box, CRS, mask and period asked.
            call : Call
                Bounds, lock, data root and stop flag of the run.

            Returns
            -------
            Loaded
                Answer of the source.
            """
            loaded = sealed(spec, request, call)
            _version_editions(variable, name, loaded.files[0], call)
            return loaded

        return run

    return wrap


curve_number_file, _read_curve_number = _user_file("curve_number")
impervious_file, _read_impervious = _user_file("impervious")
infiltration_ratio_file, _read_infiltration_ratio = _user_file("infiltration_ratio")


# %% curve_number: the sources
def _curve_map(
    name: str, legend: str, spec, request: Request, call: Call, target: Path, covers, tags=None
):
    """The curve number map at `target` from `covers()`: classes, labels, transform, crs, tags.

    Parameters
    ----------
    name : str
        Source name.
    legend : str
        Legend of the land cover, a key of `CROSSWALKS` or "custom".
    spec : CurveNumberLandCover, CurveNumberWorldcover or CurveNumberOcsge
        Curve number entry.
    request : Request
        Request of the curve number.
    call : Call
        Run context that gives the root, the bounds and the lock.
    target : Path
        Map file in the cache folder.
    covers : Callable
        Function that returns classes, labels, transform, CRS and tags.
    tags : dict or None, optional
        Further tags of the file.

    Returns
    -------
    Loaded
        The curve number raster with its file.
    """
    hsg_path = _hsg_path(spec, call)

    def build(path: Path) -> None:
        """Compute the curve number grid and write it.

        Parameters
        ----------
        path : Path
            File to write.
        """
        curve_numbers = curve_numbers_of(spec.curve_number_table)
        classes, labels, transform, crs, extra = covers()
        groups = soil_groups(
            classes.shape,
            transform,
            crs,
            hsg=spec.hsg,
            hsg_path=hsg_path,
            drained=spec.dual_soil_groups == "drained",
        )
        grid = curve_number_grid(
            classes,
            labels,
            crosswalk_of(legend, spec.classes),
            groups,
            section="[data.curve_number]",
            curve_numbers=curve_numbers,
        )
        write_grid(path, grid, transform, crs, {**(tags or {}), **extra})

    return _answer("curve_number", name, target, call, build, spec.refresh)


@_land_source("curve_number", "land_cover")
def curve_number_land_cover(spec: CurveNumberLandCover, request: Request, call: Call) -> Loaded:
    """The curve number of the user's land cover raster over the box of the request.

    Parameters
    ----------
    spec : CurveNumberLandCover
        `land_cover` entry of `[data.curve_number]`.
    request : Request
        Variable, cache folder, box, CRS, mask and period asked, from `pipeline.data._request_of`.
    call : Call
        Bounds, lock, data root and stop flag of the run.

    Returns
    -------
    Loaded
        Curve number raster on the grid of the land cover.

    Raises
    ------
    NotFoundError
        When the land cover path is not a file.
    """
    import rasterio
    from rasterio.warp import transform_bounds
    from rasterio.windows import from_bounds

    bbox = _box(request, "EPSG:4326")
    path = (spec.path if spec.path.is_absolute() else call.root / spec.path).resolve()
    if not path.is_file():
        raise NotFoundError(f"[data.curve_number] path {path} is not a file. Fix path", code="E211")
    # the bytes of the cover, not its name: an edited raster gives a new map
    digest = _cover_digest(spec, call, bbox, sha256_file(path), spec.crs, spec.nomenclature)
    target = request.folder / f"curve_number_land_cover_{digest}.tif"

    def covers():
        """Read the window of the land cover raster over the box.

        Returns
        -------
        tuple
            Class indices, labels, transform, CRS and empty tags.
        """
        with rasterio.open(str(path)) as src:
            crs = str(src.crs) if src.crs else (spec.crs or "EPSG:2154")
            window = from_bounds(*transform_bounds("EPSG:4326", crs, *bbox), src.transform)
            window = window.round_offsets().round_lengths()
            values = src.read(1, window=window, boundless=True, fill_value=src.nodata or 0)
            transform, nodata = src.window_transform(window), src.nodata
        classes, labels = coded(values, nodata)
        return classes, labels, transform, crs, {}

    return _curve_map("land_cover", spec.nomenclature, spec, request, call, target, covers)


@_land_source("curve_number", "worldcover")
def curve_number_worldcover(spec: CurveNumberWorldcover, request: Request, call: Call) -> Loaded:
    """The curve number of ESA WorldCover over the box of the request.

    Parameters
    ----------
    spec : CurveNumberWorldcover
        `worldcover` entry of `[data.curve_number]`.
    request : Request
        Variable, cache folder, box, CRS, mask and period asked, from `pipeline.data._request_of`.
    call : Call
        Bounds, lock, data root and stop flag of the run.

    Returns
    -------
    Loaded
        Curve number raster in EPSG:4326.
    """
    bbox = _box(request, "EPSG:4326")
    digest = _cover_digest(spec, call, bbox, spec.year)
    target = request.folder / f"curve_number_worldcover_{spec.year}_{digest}.tif"

    def covers():
        """Read the WorldCover classes over the box.

        Returns
        -------
        tuple
            Class indices, labels, transform, CRS and empty tags.
        """
        values, transform = worldcover_classes(call, bbox, spec.year)
        classes, labels = coded(values, 0)
        return classes, labels, transform, "EPSG:4326", {}

    return _curve_map("worldcover", "worldcover", spec, request, call, target, covers)


@_land_source("curve_number", "ocsge")
def curve_number_ocsge(spec: CurveNumberOcsge, request: Request, call: Call) -> Loaded:
    """The curve number of OCS GE over the box of the request, on its 10 m grid.

    Parameters
    ----------
    spec : CurveNumberOcsge
        `ocsge` entry of `[data.curve_number]`.
    request : Request
        Variable, cache folder, box, CRS, mask and period asked, from `pipeline.data._request_of`.
    call : Call
        Bounds, lock, data root and stop flag of the run.

    Returns
    -------
    Loaded
        Curve number raster in EPSG:2154.
    """
    import pandas as pd
    from rasterio.features import rasterize

    bbox = _box(request, "EPSG:2154")
    digest = _cover_digest(spec, call, bbox, spec.year, *_changed(spec, "pixel"))
    target = request.folder / f"curve_number_ocsge_{spec.year}_{digest}.tif"
    editions: list[str] = []

    def covers():
        """Rasterise the OCS GE cover polygons over the box.

        Returns
        -------
        tuple
            Class indices, labels, transform, CRS and the editions tag.
        """
        archives, found = department_archives(call, bbox, spec.year, "curve_number", "ocsge")
        editions.extend(found)
        frame = pd.concat([cover_polygons(a, bbox) for a in archives])
        labels = sorted({str(c) for c in frame["code_cs"]})
        index = {label: i for i, label in enumerate(labels)}
        transform, height, width = ocsge_grid(bbox, spec.pixel)
        classes = np.full((height, width), -1, dtype=np.int64)
        if not frame.empty:
            classes = rasterize(
                zip(frame.geometry, frame["code_cs"].map(lambda c: index[str(c)]), strict=True),
                out_shape=(height, width), transform=transform, fill=-1, dtype="int32",
            ).astype(np.int64)  # fmt: skip
        return classes, labels, transform, "EPSG:2154", {EDITIONS_TAG: " ".join(editions)}

    return _curve_map("ocsge", "ocsge", spec, request, call, target, covers)


# %% impervious: the sources
@_land_source("impervious", "ocsge")
def impervious_ocsge(spec: ImperviousOcsge, request: Request, call: Call) -> Loaded:
    """The sealed share of OCS GE: 1 on a sealed pixel, 0 elsewhere, at 10 m.

    Parameters
    ----------
    spec : ImperviousOcsge
        `ocsge` entry of `[data.impervious]`.
    request : Request
        Variable, cache folder, box, CRS, mask and period asked, from `pipeline.data._request_of`.
    call : Call
        Bounds, lock, data root and stop flag of the run.

    Returns
    -------
    Loaded
        Raster of the sealed share in EPSG:2154.
    """
    import pandas as pd

    bbox = _box(request, "EPSG:2154")
    digest = _digest(bbox, spec.year, *_changed(spec, "pixel"))
    target = request.folder / f"impervious_ocsge_{spec.year}_{digest}.tif"

    def build(path: Path) -> None:
        """Draw the sealed polygons and write the map.

        Parameters
        ----------
        path : Path
            File to write.
        """
        archives, editions = department_archives(call, bbox, spec.year, "impervious", "ocsge")
        sealed = pd.concat([cover_polygons(a, bbox, SEALED_COVERS) for a in archives])
        shapes = ((g, 1.0) for g in sealed.geometry)
        burn_map(path, bbox, shapes, pixel=spec.pixel, fill=0.0, editions=editions)

    return _answer("impervious", "ocsge", target, call, build, spec.refresh)


@_land_source("impervious", "worldcover")
def impervious_worldcover(spec: ImperviousWorldcover, request: Request, call: Call) -> Loaded:
    """The sealed share of WorldCover: its built-up class is 1, every other class 0.

    Parameters
    ----------
    spec : ImperviousWorldcover
        `worldcover` entry of `[data.impervious]`.
    request : Request
        Variable, cache folder, box, CRS, mask and period asked, from `pipeline.data._request_of`.
    call : Call
        Bounds, lock, data root and stop flag of the run.

    Returns
    -------
    Loaded
        Raster of the sealed share in EPSG:4326, -1 where there is no class.
    """
    bbox = _box(request, "EPSG:4326")
    target = request.folder / f"impervious_worldcover_{spec.year}_{_digest(bbox, spec.year)}.tif"

    def build(path: Path) -> None:
        """Turn the built-up class into the sealed share and write it.

        Parameters
        ----------
        path : Path
            File to write.
        """
        classes, transform = worldcover_classes(call, bbox, spec.year)
        sealed = np.where(classes == 0, -1.0, (classes == BUILT_UP_CLASS).astype("float32"))
        write_grid(path, sealed, transform, "EPSG:4326")

    return _answer("impervious", "worldcover", target, call, build, spec.refresh)


# %% infiltration_ratio: the source
@_land_source("infiltration_ratio", "ocsge")
def infiltration_ratio_ocsge(spec: InfiltrationRatioOcsge, request: Request, call: Call) -> Loaded:
    """The ratio of each OCS GE cover by its longest key. Sealed covers stay no data.

    Parameters
    ----------
    spec : InfiltrationRatioOcsge
        `ocsge` entry of `[data.infiltration_ratio]`, with its ratios.
    request : Request
        Variable, cache folder, box, CRS, mask and period asked, from `pipeline.data._request_of`.
    call : Call
        Bounds, lock, data root and stop flag of the run.

    Returns
    -------
    Loaded
        Raster of the ratio in EPSG:2154, -1 on sealed or uncovered pixels.
    """
    import pandas as pd

    bbox = _box(request, "EPSG:2154")
    ratios = json.dumps(spec.ratios, sort_keys=True)
    digest = _digest(bbox, spec.year, ratios, *_changed(spec, "pixel"))
    target = request.folder / f"infiltration_ratio_ocsge_{spec.year}_{digest}.tif"

    def build(path: Path) -> None:
        """Draw the ratio of each cover polygon and write the map.

        Parameters
        ----------
        path : Path
            File to write.

        Raises
        ------
        DataError
            When a cover of the area has no ratio.
        """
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
            pixel=spec.pixel,
            fill=-1.0,
            editions=editions,
        )

    return _answer("infiltration_ratio", "ocsge", target, call, build, spec.refresh)


# %% registry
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
