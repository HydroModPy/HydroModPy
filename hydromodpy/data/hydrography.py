"""Hydrography sources, [data.hydrography]: a river network from a file, a URL or a service.

A source answers a network of lines, a GeoDataFrame cut to the mask of the request, and burns
it on the DEM grid when the request carries one. The services are asked over the box of the
mask in their own CRS; a network already in the cache answers without a host. This file
also holds what the crossings sources share: the mask, the box and the WFS paging.
"""

from __future__ import annotations

import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, ClassVar, Final, Literal

import numpy as np
from pydantic import Field, field_validator

from hydromodpy.call import Call
from hydromodpy.errors import DataError, NotFoundError
from hydromodpy.options import Options, dev, expert, user
from hydromodpy.terrain.dem import Raster
from hydromodpy.terrain.streams import cut_network, network_in_crs

from . import cache, http
from .lock import key_of, locked_of, reject_frozen
from .rasters import cached_row, declared_crs
from .source import (
    DataSection,
    Loaded,
    RefreshOptions,
    Request,
    UrlOptions,
    WfsPaging,
    source,
    url_source,
)

# %% constants
VARIABLE: Final = "hydrography"

LICENCE = {
    "bdtopage": "etalab-2.0",
    "euhydro": "LicenseRef-Copernicus-1159-2013",
    "osm": "ODbL-1.0",
    "bdtopo": "etalab-2.0",
    "roe": "etalab-2.0",
}
"""The SPDX licence each hydrography provider states, declared at its source."""

PERMANENCE: Final = "permanence"
PERMANENT: Final = "permanent"
INTERMITTENT: Final = "intermittent"
EPHEMERAL: Final = "ephemeral"
DRY: Final = "dry"
UNKNOWN: Final = "unknown"

LAMBERT93: Final = "EPSG:2154"
WGS84: Final = "EPSG:4326"
TOPAGE_LAYER: Final = "sa:TronconHydrographique_FXX_Topage2026"
"""The reaches of metropolitan France, 2026 vintage. A new vintage changes this line."""

_PERSISTANCE: Final = "PersistanceTH"
_SANDRE_PERMANENCE: Final = {
    "permanent": PERMANENT,
    "intermittent": INTERMITTENT,
    "éphémère": EPHEMERAL,
    "sec": DRY,
    "inconnue": UNKNOWN,
}
_NUMBER_MATCHED = re.compile(rb'numberMatched="(\d+)"')
_VECTORS: Final = ("*.shp", "*.gpkg", "*.geojson")
_RASTERS: Final = ("*.tif", "*.tiff")


# %% options
class _Network(Options):
    """What every hydrography source reads: the column burned into the stream raster."""

    burn_column: str = expert(
        "FID",
        description="Column burned into the stream raster. A missing or text column becomes a "
        "number per feature.",
    )


class HydrographyFile(_Network):
    """A network of the user: a vector file of lines, or a pre-rasterized tif."""

    source: Literal["file"] = "file"
    path: Path = Field(
        examples=["data:hydrography/network.gpkg"],
        description="File or folder, relative to the project file, or data:<path>.",
    )


class HydrographyUrl(UrlOptions, _Network):
    """A network at a URL, downloaded once into the data cache."""

    source: Literal["url"] = "url"


class HydrographyBdtopage(WfsPaging, _Network):
    """Every reach of the French BD Topage, from the Sandre WFS, with its permanence."""

    source: Literal["bdtopage"] = "bdtopage"
    page_size: int = dev(
        50_000,
        ge=1,
        description="Features asked in one page of the service. Every page is read. A service "
        "may refuse a page that is too large.",
    )


class HydrographyEuhydro(WfsPaging, _Network):
    """The EU-Hydro river network, from the EEA ArcGIS REST service."""

    source: Literal["euhydro"] = "euhydro"
    group_name: str = expert(
        "River_Net_lines",
        min_length=1,
        description="MapServer group whose feature layers are read. Else any layer named "
        "after Strahler.",
    )


class HydrographyOsm(RefreshOptions, _Network):
    """The OSM waterways of the box, from the Overpass service."""

    source: Literal["osm"] = "osm"
    waterway_types: list[str] = Field(
        default_factory=lambda: ["river", "stream"],
        min_length=1,
        examples=[["river", "stream", "ditch"]],
        description="Kinds of waterway of OpenStreetMap to read, as values of its waterway tag.",
    )

    @field_validator("waterway_types")
    @classmethod
    def _named(cls, values: list[str]) -> list[str]:
        """Every waterway type has a name."""
        if any(not v.strip() for v in values):
            raise ValueError("a waterway type is empty. Name each type or drop it")
        return values


HydrographySource = Annotated[
    HydrographyFile | HydrographyUrl | HydrographyBdtopage | HydrographyEuhydro | HydrographyOsm,
    Field(discriminator="source"),
]


class HydrographyData(DataSection):
    """[data.hydrography] the mapped streams. The sources are concatenated, then cut to the mask once."""

    variable: ClassVar[str] = "hydrography"
    sources: list[HydrographySource] = Field(
        min_length=1,
        examples=[[{"source": "bdtopage"}]],
        description="Where the river network comes from. Several sources are put together.",
    )
    mask: Path | None = user(
        None,
        unset="the watershed",
        examples=["data:masks/area.gpkg"],
        description="SHP, GPKG or GeoJSON the network is cut to and the services asked over.",
    )


# %% the area asked
def shape_of(request: Request) -> tuple[Any, str]:
    """The polygon a request is cut to and asked over, and its CRS (the mask, else the box).

    Parameters
    ----------
    request : Request
        Request with a CRS and a mask or a box.

    Returns
    -------
    shape : Any
        Mask, else the polygon of the box.
    crs : str
        CRS of the shape.

    Raises
    ------
    DataError
        When the request has no CRS, or neither mask nor box.
    """
    if request.crs is not None:
        if request.mask is not None:
            return request.mask, request.crs
        if request.bbox is not None:
            from shapely.geometry import box

            return box(*request.bbox), request.crs
    raise DataError(
        f"{request.variable} is cut to a mask and asked over its box, and the request carries "
        "no mask or box with a CRS. Give the watershed mask or an extent",
        code="E207",
    )


def box_in(request: Request, crs: str) -> tuple[float, float, float, float]:
    """The box of the request in `crs`, measured on the reprojected shape.

    Parameters
    ----------
    request : Request
        Request with a CRS and a mask or a box.
    crs : str
        CRS of the box wanted.

    Returns
    -------
    xmin : float
        West edge, in the unit of `crs`.
    ymin : float
        South edge.
    xmax : float
        East edge.
    ymax : float
        North edge.
    """
    shape, shape_crs = shape_of(request)
    if str(shape_crs) == str(crs):
        return tuple(float(v) for v in shape.bounds)
    import geopandas as gpd

    return tuple(float(v) for v in gpd.GeoSeries([shape], crs=shape_crs).to_crs(crs).total_bounds)


# %% reading, burning and merging networks
def _scaffold(path: Path) -> bool:
    """Whether a file is an EXAMPLE scaffold, which is never read.

    Parameters
    ----------
    path : Path
        File path. Set in `data.hydrography._find`.

    Returns
    -------
    bool
        True for an EXAMPLE file.
    """
    stem = path.stem.upper()
    return stem == "EXAMPLE" or "_CUSTOM_EXAMPLE" in stem


def _find(folder: Path, patterns: tuple[str, ...]) -> list[Path]:
    """The files of a folder matching `patterns`, scaffolds skipped.

    Parameters
    ----------
    folder : Path
        Folder to search. Set in `data.hydrography._read`.
    patterns : tuple[str, ...]
        Glob patterns, in order of preference. Set in `data.hydrography._file_of`.

    Returns
    -------
    list[Path]
        Matching files.
    """
    return [p for pat in patterns for p in sorted(folder.glob(pat)) if not _scaffold(p)]


def _file_of(path: Path) -> Path:
    """The file a `path` names: itself, or the first raster, else the first vector of a folder.

    Parameters
    ----------
    path : Path
        File, or folder of the network. Set in `data.hydrography._read`.

    Returns
    -------
    Path
        The file to read.

    Raises
    ------
    DataError
        When the folder holds no raster or vector file.
    NotFoundError
        When the path does not exist.
    """
    if not path.exists():
        raise NotFoundError(f"hydrography path {path} does not exist. Check the path", code="E211")
    if not path.is_dir():
        return path
    found = _find(path, _RASTERS + _VECTORS)
    if not found:
        raise DataError(
            f"no raster ({', '.join(_RASTERS)}) or vector ({', '.join(_VECTORS)}) file in {path}. "
            "Add your own file or point `path` at it",
            code="E201",
        )
    return found[0]


def numeric_field(frame, field: str):
    """The values burned for `field`: the column when numeric, else the feature number from 1.

    Parameters
    ----------
    frame : geopandas.GeoDataFrame
        Network features. Set in `data.hydrography.rasterize_network`.
    field : str
        Column to burn, from `[data.hydrography]`.

    Returns
    -------
    pandas.Series
        One number per feature.
    """
    import pandas as pd

    sequential = pd.Series(range(1, len(frame) + 1), index=frame.index)
    if field not in frame.columns:
        return sequential
    try:
        return pd.to_numeric(frame[field])
    except ValueError:
        return sequential


def rasterize_network(features, grid: Raster, field: str) -> Raster:
    """Burn a network on `grid`. Float64 values, NaN where no feature, lines flattened to 2D.

    Parameters
    ----------
    features : geopandas.GeoDataFrame
        Lines of the network. From `data.hydrography.merge_networks`.
    grid : Raster
        DEM grid of the domain.
    field : str
        Column to burn, from `[data.hydrography]`.

    Returns
    -------
    Raster
        Burned values, float64, NaN where no line passes.
    """
    import shapely

    from hydromodpy.terrain import vectors

    frame = features.set_geometry(shapely.force_2d(features.geometry.to_numpy()))
    frame[field] = numeric_field(frame, field)
    burned = vectors.rasterize(frame, field, grid)
    values = burned.values.astype(float)
    values[values < 0] = np.nan
    return Raster(values, burned.transform, grid.crs, burned.nodata)


def merge_networks(networks, shape, crs: str):
    """Several networks as one, in `crs`, cut to `shape` once. An unspecified permanence is unknown.

    Parameters
    ----------
    networks : list of geopandas.GeoDataFrame
        Networks of the sources. Set in `data.hydrography._loaded`.
    shape : shapely geometry
        Polygon the result is cut to, in `crs`, from `data.hydrography.shape_of`.
    crs : str
        CRS of the result. From `data.hydrography.shape_of`.

    Returns
    -------
    geopandas.GeoDataFrame
        One network.
    """
    import geopandas as gpd
    import pandas as pd

    combined = gpd.GeoDataFrame(
        pd.concat([network_in_crs(n, crs) for n in networks], ignore_index=True), crs=crs
    )
    if PERMANENCE in combined.columns:
        combined[PERMANENCE] = combined[PERMANENCE].fillna(UNKNOWN)
    return cut_network(combined, shape, crs)


def _loaded(
    frames, request: Request, spec, files: tuple[Path, ...], warnings: tuple[str, ...] = ()
) -> Loaded:
    """The network cut to the mask and, with a grid in the request, burned on it.

    Parameters
    ----------
    frames : list of geopandas.GeoDataFrame
        Networks read, the empty ones are dropped.
    request : Request
        Its mask or box cuts the network, its grid receives the burn.
    spec : object
        Entry of `[data.hydrography]`, with `burn_column`.
    files : tuple[Path, ...]
        Files the networks were read from.
    warnings : tuple[str, ...], optional
        Warnings carried by the result. Set in `data.hydrography.hydrography_bdtopage`.

    Returns
    -------
    Loaded
        Network, and its raster when the request has a grid.

    Raises
    ------
    DataError
        When every network is empty.
    """
    shape, crs = shape_of(request)
    empty = [f for f in frames if f.empty]
    frames = [f for f in frames if not f.empty]
    if not frames:
        raise DataError(
            f"every hydrography source answered no reach ({len(empty)} empty). Check the extent and the source",
            code="E201",
        )
    network = merge_networks(frames, shape, crs)
    rasters = ()
    if request.grid is not None:
        rasters = (rasterize_network(network, request.grid, spec.burn_column),)
    return Loaded(
        variable=VARIABLE, rasters=rasters, features=network, files=files, warnings=warnings
    )


# %% source: file
def _read(spec: Any, request: Request, call: Call) -> Loaded:
    """The network of a file: a vector read as lines, a raster cut to the mask as it is.

    Parameters
    ----------
    spec : Any
        Path of the network, from `[data.hydrography]`.
    request : Request
        Mask, CRS and grid asked.
    call : Call
        Its root resolves a relative path.

    Returns
    -------
    Loaded
        Network of the file, lines or raster.
    """
    path = _file_of(spec.path if spec.path.is_absolute() else call.root / spec.path)
    if path.suffix.lower() in (".tif", ".tiff"):
        return _read_network_raster(path, request)
    import geopandas as gpd

    frame = gpd.read_file(path)
    declared_crs(frame.crs, path, VARIABLE)
    return _loaded([frame], request, spec, (path,))


def _read_network_raster(path: Path, request: Request) -> Loaded:
    """A pre-rasterized network (tif) cut to the mask of the request.

    A negative cell names no stream, so it becomes no-data, as does the raster's own no-data.

    Parameters
    ----------
    path : Path
        GeoTIFF of the network. From `data.hydrography._file_of`.
    request : Request
        Its mask or box cuts the raster.

    Returns
    -------
    Loaded
        Cut raster, negative cells and no-data as NaN.
    """
    from dataclasses import replace

    import geopandas as gpd

    from hydromodpy.terrain import vectors
    from hydromodpy.terrain.dem import read_raster

    raster = read_raster(path)
    crs = declared_crs(raster.crs, path, VARIABLE)
    shape, shape_crs = shape_of(request)
    polygon = shape
    if str(shape_crs) != crs:
        polygon = gpd.GeoSeries([shape], crs=shape_crs).to_crs(crs).iloc[0]
    cut = vectors.clip_raster(replace(raster, crs=crs), polygon, False)
    values = cut.values.astype(float)
    values[values < 0] = np.nan
    return Loaded(
        variable=VARIABLE,
        rasters=(Raster(values, cut.transform, crs, cut.nodata),),
        files=(path,),
    )


hydrography_file = source(VARIABLE, "file", kind="files")(_read)


# %% shared by the web services
def answer(
    variable: str,
    name: str,
    spec: Any,
    request: Request,
    call: Call,
    crs: str,
    question: dict,
    fetch,
):
    """The features of a service over the box of the request, from the cache or `fetch(box)`.

    Parameters
    ----------
    variable : str
        Variable asked.
    name : str
        Name of the service.
    spec : Any
        Entry of the variable in `[data]`, with `refresh`.
    request : Request
        Mask or box asked, and the cache folder.
    call : Call
        Bounds, data folder and lockfile of the run.
    crs : str
        CRS the service is asked in.
    question : dict
        Settings that change the answer, compared with those of the cached file.
    fetch : callable
        Function `fetch(box)` that asks the service and returns a GeoDataFrame.

    Returns
    -------
    tuple
        Features (GeoDataFrame) and path of the cached GPKG.
    """
    import geopandas as gpd

    box = box_in(request, crs)
    locked = locked_of(call)
    row = cached_row(call, variable, name, box, refresh=spec.refresh)
    if row is not None and (not row.fetch_metadata or row.fetch_metadata == question):
        return gpd.read_file(row.path), row.path
    reject_frozen(
        locked,
        f"forbids a download: {key_of(variable, name, None)} "
        + (
            "is not in the data cache"
            if row is None
            else "was cached for another question. Ask the cached one"
        ),
    )
    frame = fetch(box)
    if frame.crs is None:
        frame = frame.set_crs(WGS84)
    request.folder.mkdir(parents=True, exist_ok=True)
    path = request.folder / f"{variable}_{name}_{cache.bbox_hash(box)}.gpkg"
    part = path.with_name(f".{path.stem}.{os.getpid()}.part{path.suffix}")
    try:
        frame.to_file(part, driver="GPKG", layer=path.stem)
        part.replace(path)
    finally:
        part.unlink(missing_ok=True)
    row = cache.record(
        call.data_root,
        path,
        variable=variable,
        source=name,
        bbox=box,
        crs=str(frame.crs),
        license=LICENCE[name],
        fetch_metadata=question or None,
        fetched_at=datetime.now(UTC),
        locked=locked,
    )
    cache.subsume(call.data_root, row)
    return frame, path


def excerpt(body: bytes, limit: int = 300) -> str:
    """The text of an error body, tags stripped, on one short line.

    Parameters
    ----------
    body : bytes
        Body of an HTTP answer.
    limit : int, optional
        Longest text returned, in characters.

    Returns
    -------
    str
        The text, or `<empty body>`.
    """
    text = body[:8192].decode("utf-8", "replace")
    return " ".join(re.sub(r"<[^>]*>?", " ", text).split())[:limit] or "<empty body>"


def wfs_pages(
    call: Call,
    url: str,
    typename: str,
    bbox,
    *,
    page_size: int,
    sort_by: str,
    parse_page,
    identify,
    label: str,
    timeout: float,
    output_format: str | None = None,
    properties: tuple[str, ...] | None = None,
):
    """Yield the features of a WFS layer that touch a box, one page at a time, in Lambert-93.

    Each request waits `timeout` seconds at most.

    `STARTINDEX` moves by `COUNT`, never by what arrived, because the server drops the features
    that miss the box after it pages. The loop ends on the total from a `hits` request, never on
    a short page. A refused or unstable answer is an E204.

    Parameters
    ----------
    call : Call
        Bounds and network numbers of the requests.
    url : str
        Address of the WFS.
    typename : str
        Name of the layer.
    bbox : tuple of float
        Box (xmin, ymin, xmax, ymax) in Lambert-93, in m.
    page_size : int
        Features asked in one page.
    sort_by : str
        Property that keeps the pages in one order.
    parse_page : callable
        Function that turns the body of a page into features.
    identify : callable
        Function that gives the key of a feature, to find repeats.
    label : str
        Name of the service in the messages.
    timeout : float
        Longest wait for one request, in s. From `NetworkNumbers.crossing_time_limit` or
        `NetworkNumbers.river_time_limit`.
    output_format : str | None, optional
        Output format asked, None for the default of the service.
    properties : tuple[str, ...] | None, optional
        Properties asked, None for all.

    Yields
    ------
    list
        Features of one page.

    Raises
    ------
    DataError
        When the service refuses, repeats or loses features.
    """

    def body_of(response) -> bytes:
        """Read the body of a WFS answer and refuse an error.

        Parameters
        ----------
        response : requests.Response
            Answer of the service. From `data.http.get`.

        Returns
        -------
        bytes
            Body of the answer.

        Raises
        ------
        DataError
            When the answer is an error report or has a status of 400 or more.
        """
        body = response.content or b""
        status = getattr(response, "status_code", 200)
        if (
            b"ExceptionReport" in body[:4096]
            or b"MapServer Message" in body[:4096]
            or (isinstance(status, int) and status >= 400)
        ):
            why = f"HTTP {status}" if isinstance(status, int) and status >= 400 else "refused it"
            raise DataError(f"{label} {why} on {typename!r}: {excerpt(body)}", code="E204")
        return body

    xmin, ymin, xmax, ymax = (float(v) for v in bbox)
    urn = "urn:ogc:def:crs:EPSG::2154"
    base = {
        "SERVICE": "WFS",
        "VERSION": "2.0.0",
        "REQUEST": "GetFeature",
        "TYPENAMES": typename,
        "BBOX": f"{xmin!r},{ymin!r},{xmax!r},{ymax!r},{urn}",
        "SRSNAME": urn,
    }
    hits = body_of(http.get(call, url, {**base, "RESULTTYPE": "hits"}, timeout=timeout))
    found = _NUMBER_MATCHED.search(hits[:4096])
    if found is None:
        raise DataError(
            f"{label} answered a hits request on {typename!r} without numberMatched: "
            f"{excerpt(hits)}. The service is broken or under maintenance: try again later",
            code="E204",
        )
    expected = int(found.group(1))
    if expected == 0:
        return
    seen: set = set()
    start = 0
    empty_run = 0
    empty_pages = http.network_of(call).empty_pages
    while len(seen) < expected:
        extra = {"COUNT": str(page_size), "STARTINDEX": str(start), "SORTBY": sort_by}
        if output_format is not None:
            extra["outputFormat"] = output_format
        if properties is not None:
            extra["PROPERTYNAME"] = ",".join(properties)
        page = parse_page(body_of(http.get(call, url, {**base, **extra}, timeout=timeout)))
        if page:
            keys = [identify(f) for f in page]
            repeated = len(keys) - len(set(keys) - seen)
            if repeated:
                raise DataError(
                    f"{label} repeated {repeated} features of {typename!r} across pages",
                    code="E204",
                )
            seen.update(keys)
            empty_run = 0
            yield page
        else:
            empty_run += 1
            if empty_run >= empty_pages:
                break
        start += page_size
    if len(seen) != expected:
        raise DataError(
            f"{label} announced {expected} features of {typename!r} and delivered {len(seen)}: "
            "the paging lost some. Try again later",
            code="E204",
        )


# %% source: BD Topage
def _topage_page(body: bytes) -> list[dict]:
    """One GeoJSON page as plain rows, in Lambert-93 as asked.

    Parameters
    ----------
    body : bytes
        GeoJSON body of one page.

    Returns
    -------
    list[dict]
        One dict per reach.

    Raises
    ------
    DataError
        When the body is no JSON object or is not in Lambert-93.
    """
    import io

    import geopandas as gpd

    if not body.lstrip().startswith(b"{"):
        raise DataError(
            f"Sandre WFS answered a page of {TOPAGE_LAYER!r} with something that is not a JSON "
            f"object: {excerpt(body)}. Try again later",
            code="E204",
        )
    page = gpd.read_file(io.BytesIO(body))
    if len(page) and page.crs != LAMBERT93:
        raise DataError(
            f"Sandre WFS sent a page of {TOPAGE_LAYER!r} in {page.crs}, not in {LAMBERT93} as "
            "asked. Its features would be misplaced, so the page is refused. Ask again later",
            code="E204",
        )
    return page.to_dict("records")


def _topage_features(call: Call, bbox, page_size: int):
    """Every reach touching `bbox`, in Lambert-93, whole (a reach on the edge is not cut).

    Parameters
    ----------
    call : Call
        Bounds, network numbers and addresses of the requests.
    bbox : tuple of float
        Box (xmin, ymin, xmax, ymax) in Lambert-93, in m, from `data.hydrography.box_in`.
    page_size : int
        Features asked in one page, from `[data.hydrography]`.

    Returns
    -------
    geopandas.GeoDataFrame
        Reaches in Lambert-93.
    """
    import geopandas as gpd
    import pandas as pd

    network = http.network_of(call)
    frames = [
        gpd.GeoDataFrame(page, geometry="geometry", crs=LAMBERT93)
        for page in wfs_pages(
            call,
            network.addresses.sandre_rivers,
            TOPAGE_LAYER,
            bbox,
            page_size=page_size,
            sort_by="gid",
            parse_page=_topage_page,
            identify=lambda row: row.get("gid") if "gid" in row else id(row),
            label="Sandre WFS",
            timeout=network.river_time_limit,
            output_format="geojson",
        )
    ]
    if not frames:
        return gpd.GeoDataFrame(geometry=[], crs=LAMBERT93)
    frame = gpd.GeoDataFrame(pd.concat(frames, ignore_index=True), crs=LAMBERT93)
    for column in [c for c in frame.columns if c != "geometry" and frame[c].dtype == object]:
        frame[column] = frame[column].where(lambda s: s != "", None)  # '' means none
    return frame


def with_permanence(frame) -> tuple[Any, tuple[str, ...]]:
    """Add the `permanence` column read off `PersistanceTH`. An unlisted value is `unknown`, warned.

    Parameters
    ----------
    frame : geopandas.GeoDataFrame
        Reaches of the BD Topage, changed in place. From `data.hydrography._topage_features`.

    Returns
    -------
    frame : Any
        The reaches with their `permanence` column.
    notes : tuple[str, ...]
        Warnings about unlisted values, empty when there is none.

    Raises
    ------
    DataError
        When `PersistanceTH` is missing.
    """
    if frame.empty:
        return frame, ()
    if _PERSISTANCE not in frame.columns:
        raise DataError(
            f"BD Topage {TOPAGE_LAYER} answered reaches without {_PERSISTANCE}, so the permanent "
            "reaches cannot be read. The layer changed: update the vintage",
            code="E204",
        )
    values = frame[_PERSISTANCE]
    mapped = values.map(
        lambda v: _SANDRE_PERMANENCE.get(v.strip().lower()) if isinstance(v, str) else None
    )
    unknown = sorted({str(v) for v in values[mapped.isna() & values.notna()]})
    frame[PERMANENCE] = mapped.fillna(UNKNOWN).astype(object)
    notes = (f"BD Topage {_PERSISTANCE} holds values read as 'unknown': {', '.join(unknown)}",)
    return frame, notes if unknown else ()


def permanent_reaches(network):
    """The reaches that flow all year: the `permanent` rows of the `permanence` column.

    Returns None when the network carries no `permanence` column: a network that does not
    say which reaches are permanent has no permanent part, and returning the whole one
    would be a wrong answer.

    Parameters
    ----------
    network : geopandas.GeoDataFrame
        River network, or None. Set in `calibration.targets.prepare_network_target`.

    Returns
    -------
    geopandas.GeoDataFrame
        Permanent reaches, or None.
    """
    if network is None or PERMANENCE not in getattr(network, "columns", ()):
        return None
    return network[network[PERMANENCE] == PERMANENT]


@source(
    VARIABLE,
    "bdtopage",
    kind="features",
    period="refused",
    license=LICENCE["bdtopage"],
)
def hydrography_bdtopage(spec: HydrographyBdtopage, request: Request, call: Call) -> Loaded:
    """The BD Topage network over the box, with the `permanence` column of each reach.

    Parameters
    ----------
    spec : HydrographyBdtopage
        Entry `bdtopage` of `[data.hydrography]`.
    request : Request
        Mask, CRS and grid asked.
    call : Call
        Bounds, data folder and lockfile of the run.

    Returns
    -------
    Loaded
        Network with the permanence of its reaches.
    """
    notes: list[str] = []

    def fetch(box):
        """Ask the BD Topage reaches over a box and add their permanence.

        Parameters
        ----------
        box : tuple of float
            Box (xmin, ymin, xmax, ymax) in Lambert-93, in m, from `data.hydrography.box_in`.

        Returns
        -------
        geopandas.GeoDataFrame
            Reaches, the warnings being kept aside.
        """
        frame, found = with_permanence(_topage_features(call, box, spec.page_size))
        notes.extend(found)
        return frame

    frame, path = answer(
        VARIABLE, "bdtopage", spec, request, call, LAMBERT93, {"typename": TOPAGE_LAYER}, fetch
    )
    return _loaded([frame], request, spec, (path,), tuple(notes))


# %% source: EU-Hydro
def _arcgis(call: Call, url: str, params: dict) -> dict:
    """One ArcGIS REST answer as a dict, refused when the service reports an error.

    Parameters
    ----------
    call : Call
        Bounds and network numbers of the request.
    url : str
        Address of the REST resource. From `ServiceAddresses.eu_hydro` or set in
        `data.hydrography._euhydro_features`.
    params : dict
        Query parameters. Set in `data.hydrography._euhydro_features`.

    Returns
    -------
    dict
        Decoded answer.

    Raises
    ------
    DataError
        When the service answers nothing or an error.
    """
    data = http.get_json(call, url, params, timeout=http.network_of(call).river_time_limit)
    if not isinstance(data, dict):
        raise DataError(f"EU-Hydro answered nothing at {url}. Check the service", code="E204")
    if "error" in data:
        raise DataError(f"ArcGIS error at {url}: {data['error']}. Check the layer", code="E204")
    return data


def _euhydro_layers(listing: dict, group_name: str) -> list[int]:
    """The feature layers of the MapServer group, or any layer named after Strahler.

    Parameters
    ----------
    listing : dict
        Description of the MapServer, with its `layers`. From `data.hydrography._arcgis`.
    group_name : str
        Group whose feature layers are read, from `[data.hydrography]`.

    Returns
    -------
    list[int]
        Sorted ids of the layers.
    """
    layers = listing.get("layers", [])
    groups = {
        ly["id"]
        for ly in layers
        if ly.get("type") == "Group Layer" and ly.get("name") == group_name
    }
    ids = [
        int(ly["id"])
        for ly in layers
        if ly.get("type") == "Feature Layer" and ly.get("parentLayerId") in groups
    ]
    if not ids:  # the group was renamed: fall back on any layer named after Strahler
        ids = [
            int(ly["id"])
            for ly in layers
            if ly.get("type") == "Feature Layer" and "Strahler" in (ly.get("name") or "")
        ]
    return sorted(set(ids))


def _euhydro_features(call: Call, box, group_name: str, page_size: int):
    """Every feature of the group's layers touching `box` (WGS84), with its layer id and name.

    Parameters
    ----------
    call : Call
        Bounds, network numbers and addresses of the requests.
    box : tuple of float
        Box (xmin, ymin, xmax, ymax) in WGS 84, in degrees, from `data.hydrography.box_in`.
    group_name : str
        Group whose feature layers are read, from `[data.hydrography]`.
    page_size : int
        Features asked in one page, from `[data.hydrography]`.

    Returns
    -------
    geopandas.GeoDataFrame
        Features in WGS 84 with `layer_id` and `layer_name`.

    Raises
    ------
    DataError
        When the service fails or the paging goes past `most_features`.
    """
    import geopandas as gpd
    import pandas as pd

    network = http.network_of(call)
    server = network.addresses.eu_hydro
    layers = _euhydro_layers(_arcgis(call, server, {"f": "pjson"}), group_name)
    names = {i: _arcgis(call, f"{server}/{i}", {"f": "pjson"}).get("name", str(i)) for i in layers}
    frames = []
    for layer in layers:
        features: list = []
        offset = 0
        while True:
            params = {
                "f": "geojson",
                "where": "1=1",
                "outFields": "*",
                "returnGeometry": "true",
                "geometry": f"{box[0]},{box[1]},{box[2]},{box[3]}",
                "geometryType": "esriGeometryEnvelope",
                "inSR": 4326,
                "outSR": 4326,
                "spatialRel": "esriSpatialRelIntersects",
                "resultOffset": offset,
                "resultRecordCount": page_size,
                "orderByFields": "OBJECTID",
            }
            data = _arcgis(call, f"{server}/{layer}/query", params)
            batch = data.get("features", [])
            features.extend(batch)
            if len(batch) < page_size and not data.get("exceededTransferLimit", False):
                break
            offset += page_size
            if offset > network.most_features:
                raise DataError(
                    f"EU-Hydro paging went past {network.most_features} features. Narrow the "
                    "extent, or raise [data.network] most_features",
                    code="E204",
                )
        if features:
            frame = gpd.GeoDataFrame.from_features(features, crs=WGS84)
            frame["layer_id"] = layer
            frame["layer_name"] = names[layer]
            frames.append(frame)
    if not frames:
        return gpd.GeoDataFrame(geometry=[], crs=WGS84)
    return gpd.GeoDataFrame(pd.concat(frames, ignore_index=True), crs=WGS84)


@source(
    VARIABLE,
    "euhydro",
    kind="features",
    period="refused",
    license=LICENCE["euhydro"],
)
def hydrography_euhydro(spec: HydrographyEuhydro, request: Request, call: Call) -> Loaded:
    """The EU-Hydro network over the box of the request.

    Parameters
    ----------
    spec : HydrographyEuhydro
        Entry `euhydro` of `[data.hydrography]`.
    request : Request
        Mask, CRS and grid asked.
    call : Call
        Bounds, data folder and lockfile of the run.

    Returns
    -------
    Loaded
        Network of the EU-Hydro.
    """
    frame, path = answer(
        VARIABLE,
        "euhydro",
        spec,
        request,
        call,
        WGS84,
        {"group_name": spec.group_name},
        lambda box: _euhydro_features(call, box, spec.group_name, spec.page_size),
    )
    return _loaded([frame], request, spec, (path,))


# %% source: OpenStreetMap
def _osm_features(call: Call, box, types: list[str]):
    """The OSM waterways of `types` touching `box` (WGS84) as lines with their intermittence.

    Parameters
    ----------
    call : Call
        Bounds, network numbers and addresses of the request.
    box : tuple of float
        Box (xmin, ymin, xmax, ymax) in WGS 84, in degrees, from `data.hydrography.box_in`.
    types : list[str]
        Values of the `waterway` tag, from `[data.hydrography]`.

    Returns
    -------
    geopandas.GeoDataFrame
        Lines in WGS 84 with `id`, `waterway` and `intermit`.

    Raises
    ------
    DataError
        When Overpass answers nothing.
    """
    import geopandas as gpd
    from shapely.geometry import LineString

    minx, miny, maxx, maxy = box
    clauses = "\n".join(
        f'  way["waterway"="{t}"]({miny},{minx},{maxy},{maxx});\n'
        f'  relation["waterway"="{t}"]({miny},{minx},{maxy},{maxx});'
        for t in types
    )
    network = http.network_of(call)
    data = http.get_json(
        call,
        network.addresses.overpass,
        {"data": f"[out:json];\n(\n{clauses}\n);\nout geom;"},
        timeout=network.river_time_limit,
    )
    if not isinstance(data, dict):
        raise DataError("Overpass answered nothing. Try again later", code="E204")
    rows = []
    for element in data.get("elements", []):
        coords = [(n["lon"], n["lat"]) for n in element.get("geometry", [])]
        tags = element.get("tags", {})
        if len(coords) < 2 or tags.get("waterway", "") not in types:
            continue
        rows.append(
            {
                "geometry": LineString(coords),
                "id": element["id"],
                "waterway": tags["waterway"],
                "intermit": 2 if tags.get("intermittent", "no") == "yes" else 1,
            }
        )
    return gpd.GeoDataFrame(rows, crs=WGS84) if rows else gpd.GeoDataFrame(geometry=[], crs=WGS84)


@source(VARIABLE, "osm", kind="features", period="refused", license=LICENCE["osm"])
def hydrography_osm(spec: HydrographyOsm, request: Request, call: Call) -> Loaded:
    """The OSM network over the box of the request.

    Parameters
    ----------
    spec : HydrographyOsm
        Entry `osm` of `[data.hydrography]`.
    request : Request
        Mask, CRS and grid asked.
    call : Call
        Bounds, data folder and lockfile of the run.

    Returns
    -------
    Loaded
        Network of OpenStreetMap.
    """
    frame, path = answer(
        VARIABLE,
        "osm",
        spec,
        request,
        call,
        WGS84,
        {"waterway_types": list(spec.waterway_types)},
        lambda box: _osm_features(call, box, list(spec.waterway_types)),
    )
    return _loaded([frame], request, spec, (path,))


# %% registry
SOURCES = {
    "hydrography_file": hydrography_file,
    "hydrography_url": url_source(VARIABLE, _read),
    "hydrography_bdtopage": hydrography_bdtopage,
    "hydrography_euhydro": hydrography_euhydro,
    "hydrography_osm": hydrography_osm,
}

SECTIONS = {"hydrography": HydrographyData}
