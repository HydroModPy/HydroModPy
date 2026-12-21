"""Hydrography sources, [data.hydrography]: a river network from a file, a URL or a service.

A source answers a network of lines, a GeoDataFrame cut to the mask of the request and held
in the CRS of the mask. When the request carries the DEM grid, it also burns the network on
that grid (`rasterize_network`), the way the v2 wrote `streams.tif`. A raster given as a file
is cut to the mask and returned as a raster.

The services are asked over the box of the mask in their own CRS. A network that is already
in the cache (`hydrography_<source>_<box hash>.gpkg` and its sidecar) answers without a host.
This file also holds what the crossings sources share: the mask and the WFS paging.
"""

from __future__ import annotations

import os
import re
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Final, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, field_validator

from hydromodpy.call import Call
from hydromodpy.errors import DataError, NotFoundError
from hydromodpy.terrain.dem import Raster
from hydromodpy.terrain.streams import cut_network, network_in_crs

from . import cache, http
from .lock import locked_of, reject_frozen_download
from .source import LICENCES, Loaded, Request, UrlOptions, source, url_source

VARIABLE: Final = "hydrography"

PERMANENCE: Final = "permanence"
PERMANENT: Final = "permanent"
INTERMITTENT: Final = "intermittent"
EPHEMERAL: Final = "ephemeral"
DRY: Final = "dry"
UNKNOWN: Final = "unknown"

SANDRE_URL: Final = "https://services.sandre.eaufrance.fr/geo/sandre"
LAMBERT93: Final = "EPSG:2154"
WGS84: Final = "EPSG:4326"
TOPAGE_LAYER: Final = "sa:TronconHydrographique_FXX_Topage2026"
"""The reaches of metropolitan France, 2026 vintage. A new vintage changes this line."""
EUHYDRO_URL: Final = (
    "https://image.discomap.eea.europa.eu/arcgis/rest/services"
    "/EUHydro/EUHydro_RiverNetworkDatabase/MapServer"
)
OVERPASS_URL: Final = "https://overpass-api.de/api/interpreter"

_PERSISTANCE: Final = "PersistanceTH"
_SANDRE_PERMANENCE: Final = {
    "permanent": PERMANENT,
    "intermittent": INTERMITTENT,
    "éphémère": EPHEMERAL,
    "sec": DRY,
    "inconnue": UNKNOWN,
}
_MAX_EMPTY_PAGES: Final = 3
_PAGING_GUARD: Final = 2_000_000
_NUMBER_MATCHED = re.compile(rb'numberMatched="(\d+)"')
_VECTORS: Final = ("*.shp", "*.gpkg", "*.geojson")
_RASTERS: Final = ("*.tif", "*.tiff")
_NODATA: Final = -32768

# -- options ---------------------------------------------------------------------------------


class _Network(BaseModel):
    """What every hydrography source shares."""

    model_config = ConfigDict(extra="forbid")

    rasterize_field: str = Field(
        "FID",
        description=(
            "Attribute column whose values are burned into the stream raster. A column the "
            "layer lacks, or a column of text, is replaced by a number per feature."
        ),
    )


class _Online(_Network):
    """What a source that downloads shares."""

    force_refresh: bool = Field(False, description="Download again instead of reading the cache.")


class HydrographyFile(_Network):
    """A vector file (SHP, GPKG, GeoJSON), a raster (TIF), or a folder holding one."""

    source: Literal["file"] = "file"
    path: Path = Field(
        description="File or folder. Relative: project folder, workspace:<name> reads data/<variable>/<name>."
    )


class HydrographyUrl(UrlOptions, _Network):
    """A remote network file, read as a file once cached."""

    source: Literal["url"] = "url"


class HydrographyBdtopage(_Online):
    """Every reach of the French BD Topage, from the Sandre WFS, with its permanence."""

    source: Literal["bdtopage"] = "bdtopage"
    page_size: int = Field(50_000, ge=1, description="Features of one WFS page.")


class HydrographyEuhydro(_Online):
    """The EEA EU-Hydro river network, from the Discomap MapServer."""

    source: Literal["euhydro"] = "euhydro"
    group_name: str = Field(
        "River_Net_lines", min_length=1, description="MapServer group of the network layers."
    )
    euhydro_page_size: int = Field(1000, ge=1, description="Features of one REST page.")


class HydrographyOsm(_Online):
    """OpenStreetMap waterways, from the Overpass API."""

    source: Literal["osm"] = "osm"
    waterway_types: list[str] = Field(
        default_factory=lambda: ["river", "stream"],
        min_length=1,
        description="Values of the OSM waterway tag to fetch.",
    )

    @field_validator("waterway_types")
    @classmethod
    def _named(cls, values: list[str]) -> list[str]:
        if any(not v.strip() for v in values):
            raise ValueError("a waterway type is empty. Name each type or drop it")
        return values


HydrographySource = Annotated[
    HydrographyFile | HydrographyUrl | HydrographyBdtopage | HydrographyEuhydro | HydrographyOsm,
    Field(discriminator="source"),
]


class HydrographyData(BaseModel):
    """[data.hydrography]. The sources are concatenated, then cut to the mask once."""

    model_config = ConfigDict(extra="forbid")

    sources: list[HydrographySource] = Field(min_length=1, description="At least one source.")
    mask_path: Path | None = Field(
        None,
        description=(
            "SHP, GPKG, GeoJSON or TIF whose shape the network is cut to and whose box the "
            "services are asked over. A project run fills it from the watershed."
        ),
    )


# -- the mask and the box ------------------------------------------------------------------


def read_mask(path: Path | str) -> tuple[Any, str]:
    """The polygon of a mask file and its CRS.

    A vector gives the union of its features. A raster gives the convex hull of its valid
    cells, because a catchment mask is a rectangle that is mostly no-data.
    """
    file = Path(path)
    if not file.is_file():
        raise NotFoundError(f"mask file {file} does not exist. Give an existing file", code="E211")
    suffix = file.suffix.lower()
    if suffix in (".shp", ".gpkg", ".geojson"):
        import geopandas as gpd

        frame = gpd.read_file(file)
        if frame.empty:
            raise DataError(
                f"mask file {file} holds no feature. Give a mask with a shape", code="E201"
            )
        shape, crs = frame.geometry.union_all(), frame.crs
    elif suffix in (".tif", ".tiff"):
        shape, crs = _raster_hull(file)
    else:
        raise DataError(
            f"mask format {suffix!r} is not supported. Use SHP, GPKG, GeoJSON or TIF", code="E201"
        )
    if crs is None:
        raise DataError(
            f"mask {file} declares no CRS, so its shape means nothing. Write the file with a CRS",
            code="E201",
        )
    return shape, str(crs)


def _raster_hull(file: Path) -> tuple[Any, Any]:
    import rasterio
    from rasterio.features import shapes
    from shapely.geometry import shape
    from shapely.ops import unary_union

    with rasterio.open(file) as src:
        data = src.read(1)
        valid = data != src.nodata if src.nodata is not None else data != 0
        parts = [
            shape(g)
            for g, value in shapes(valid.astype("uint8"), transform=src.transform)
            if value == 1
        ]
        crs = src.crs
    if not parts:
        raise DataError(
            f"mask raster {file} has no valid cell. Give a mask with a shape", code="E201"
        )
    return unary_union(parts).convex_hull, crs


def shape_of(request: Request) -> tuple[Any, str]:
    """The polygon a request is cut to and asked over, and its CRS (the mask, else the box)."""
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
    """The box of the request in `crs`, measured on the reprojected shape."""
    shape, shape_crs = shape_of(request)
    if str(shape_crs) == str(crs):
        return tuple(float(v) for v in shape.bounds)
    import geopandas as gpd

    return tuple(float(v) for v in gpd.GeoSeries([shape], crs=shape_crs).to_crs(crs).total_bounds)


# -- reading a file ------------------------------------------------------------------------


def _scaffold(path: Path) -> bool:
    stem = path.stem.upper()
    return stem == "EXAMPLE" or "_CUSTOM_EXAMPLE" in stem


def _find(folder: Path, patterns: tuple[str, ...]) -> list[Path]:
    return [p for pat in patterns for p in sorted(folder.glob(pat)) if not _scaffold(p)]


def _file_of(path: Path) -> Path:
    """The file a `path` names: itself, or the first raster, else the first vector of a folder."""
    if not path.exists():
        raise NotFoundError(f"hydrography path {path} does not exist. Check the path", code="E211")
    if not path.is_dir():
        return path
    found = _find(path, _RASTERS) or _find(path, _VECTORS)
    if not found:
        raise DataError(
            f"no vector or raster file ({', '.join(_VECTORS + _RASTERS)}) in {path}. "
            "Add your own file or point `path` at it",
            code="E201",
        )
    return found[0]


def _declared(crs: object, path: Path) -> str:
    text = "" if crs is None else str(crs).strip()
    if not text:
        raise DataError(
            f"hydrography file {path} declares no CRS and none is guessed. Write the CRS into "
            "the file (gdal_edit.py -a_srs for a raster, ogr2ogr -a_srs for a vector)",
            code="E201",
        )
    return text


# -- burning a network on the grid ---------------------------------------------------------


def numeric_field(frame, field: str):
    """The values burned for `field`: the column when numeric, else the feature number from 1."""
    import pandas as pd

    sequential = pd.Series(range(1, len(frame) + 1), index=frame.index)
    if field not in frame.columns:
        return sequential
    try:
        return pd.to_numeric(frame[field])
    except ValueError:
        return sequential


def rasterize_network(features, grid: Raster, field: str) -> Raster:
    """Burn a network on `grid`. Float64 values, NaN where no feature, no-data -32768.

    The kind of the first geometry picks the Whitebox tool. The layer goes through a
    shapefile first, as in the v2, so a column name is cut to ten letters before `field` is
    looked up and a mixed layer is read back with one kind of line.
    """
    import geopandas as gpd

    from hydromodpy.terrain import whitebox

    with tempfile.TemporaryDirectory() as folder:
        shp = Path(folder) / "streams.shp"
        features.to_file(shp)
        frame = gpd.read_file(shp)
        frame[field] = numeric_field(frame, field)
        burned = whitebox.rasterize(frame, field, grid, Path(folder))
    values = burned.values.astype(float)
    values[values < 0] = np.nan
    return Raster(values, burned.transform, grid.crs, burned.nodata)


def merge_networks(networks, shape, crs: str):
    """Several networks as one, in `crs`, cut to `shape` once.

    Each source is moved to the CRS of the mask before the concatenation, because BD Topage
    answers in Lambert-93 and the others in WGS84. A reach that does not say its permanence
    is unknown, never permanent.
    """
    import geopandas as gpd
    import pandas as pd

    combined = gpd.GeoDataFrame(
        pd.concat([network_in_crs(n, crs) for n in networks], ignore_index=True), crs=crs
    )
    if PERMANENCE in combined.columns:
        combined[PERMANENCE] = combined[PERMANENCE].fillna(UNKNOWN)
    return cut_network(combined, shape, crs)


def permanent_reaches(network):
    """The reaches that flow all year, or None when the network does not say or none does."""
    if PERMANENCE not in network.columns:
        return None
    kept = network[network[PERMANENCE] == PERMANENT]
    return None if kept.empty else kept


def _cut_raster(path: Path, shape, crs: str) -> Raster:
    """A raster given as a file, cut to the mask. Float64, NaN below zero."""
    import geopandas as gpd
    import rasterio
    from rasterio.mask import mask as rio_mask

    with rasterio.open(path) as src:
        raster_crs = src.crs
        mask_frame = gpd.GeoDataFrame(geometry=[shape], crs=crs)
        if str(crs) != str(raster_crs):
            mask_frame = mask_frame.to_crs(raster_crs)
        image, transform = rio_mask(src, [mask_frame.geometry.iloc[0]], crop=True, nodata=_NODATA)
    values = image[0].astype(float)
    values[values < 0] = np.nan
    return Raster(values, tuple(transform)[:6], str(raster_crs), float(_NODATA))


def _loaded(
    frames, request: Request, spec, files: tuple[Path, ...], warnings: tuple[str, ...] = ()
) -> Loaded:
    """The network cut to the mask and, with a grid in the request, burned on it."""
    shape, crs = shape_of(request)
    empty = [f for f in frames if f.empty]
    frames = [f for f in frames if not f.empty]
    if not frames:
        raise DataError(
            f"every hydrography source answered no reach ({len(empty)} empty). "
            "Check the extent and the source",
            code="E201",
        )
    network = merge_networks(frames, shape, crs)
    rasters = ()
    if request.grid is not None:
        rasters = (rasterize_network(network, request.grid, spec.rasterize_field),)
    return Loaded(
        variable=VARIABLE, rasters=rasters, features=network, files=files, warnings=warnings
    )


# -- the file source -----------------------------------------------------------------------


def _read(spec: Any, request: Request, call: Call) -> Loaded:
    """The network of a file. The url source reads the cached file through this function."""
    import geopandas as gpd

    path = _file_of(call.data_root / spec.path)
    if path.suffix.lower() in (".tif", ".tiff"):
        import rasterio

        with rasterio.open(path) as src:
            _declared(src.crs, path)
        shape, crs = shape_of(request)
        return Loaded(variable=VARIABLE, rasters=(_cut_raster(path, shape, crs),), files=(path,))
    frame = gpd.read_file(path)
    _declared(frame.crs, path)
    return _loaded([frame], request, spec, (path,))


hydrography_file = source(VARIABLE, "file", kind="files")(_read)


# -- the cache of a downloaded network -------------------------------------------------------


def _no_host(spec: Any) -> tuple[str, ...]:
    """A cached network needs no host. The client checks the host of a miss."""
    return ()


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

    `question` is what the service is asked besides the box (layer, waterway types). A row
    recorded for another question is a miss. A new answer is written as
    `<variable>_<name>_<box hash>.gpkg` with its sidecar, and the rows it contains leave.
    """
    import geopandas as gpd

    box = box_in(request, crs)
    locked = locked_of(call)
    if spec.force_refresh:
        reject_frozen_download(
            locked,
            variable=variable,
            source=name,
            station_id=None,
            detail="is asked for with force_refresh, which the cache cannot answer. Drop it",
        )
    else:
        row = cache.find(cache.scan(call.data_root), variable, name, bbox=box, locked=locked)
        if row is not None and cache.is_stale(row):
            if locked is not None:
                raise DataError(
                    f"Frozen data mode detected a SHA-256 mismatch for {variable}/{name}/-: "
                    f"{row.path} changed after hydromodpy.lock pinned it. Restore the file",
                    code="E210",
                )
            cache.forget(row)
            row = None
        if row is not None and (not row.fetch_metadata or row.fetch_metadata == question):
            return gpd.read_file(row.path), row.path
        reject_frozen_download(
            locked,
            variable=variable,
            source=name,
            station_id=None,
            detail="was cached for another question. Ask the cached one",
        )
    frame = fetch(box)
    if frame.crs is None:
        frame = frame.set_crs(WGS84)
    request.folder.mkdir(parents=True, exist_ok=True)
    path = request.folder / f"{variable}_{name}_{cache.bbox_hash(box)}.gpkg"
    part = path.with_name(f".{path.stem}.{os.getpid()}.part{path.suffix}")
    try:
        frame.to_file(part, driver="GPKG", layer=path.stem)
        os.replace(part, path)
    finally:
        part.unlink(missing_ok=True)
    row = cache.record(
        call.data_root,
        path,
        variable=variable,
        source=name,
        bbox=box,
        crs=str(frame.crs),
        license=LICENCES.get(name),
        fetch_metadata=question or None,
        fetched_at=datetime.now(UTC),
        locked=locked,
    )
    cache.subsume(call.data_root, row)
    return frame, path


# -- WFS paging, shared with the crossings -----------------------------------------------


def checked_body(response, typename: str, label: str = "Sandre WFS") -> bytes:
    """The body of an answer, or the refusal it carries as an E204."""
    body = response.content or b""
    head = body[:4096]
    if b"ExceptionReport" in head or b"MapServer Message" in head:
        raise DataError(
            f"{label} refused a request on {typename!r}: {excerpt(body)}. Check the layer and the box",
            code="E204",
        )
    status = getattr(response, "status_code", 200)
    if isinstance(status, int) and status >= 400:
        raise DataError(
            f"{label} answered HTTP {status} on {typename!r}: {excerpt(body)}. Try again later",
            code="E204",
        )
    return body


def excerpt(body: bytes, limit: int = 300) -> str:
    """The readable text of a body, markup removed, at most `limit` characters."""
    text = body[:8192].decode("utf-8", "replace")
    words = " ".join(re.sub(r"<[^>]*>?", " ", text).split())
    return words[:limit] or "<empty body>"


def wfs_params(typename: str, bbox: tuple[float, float, float, float]) -> dict[str, str]:
    """`BBOX` and `SRSNAME` together, in Lambert-93. A box without its SRSNAME is widened."""
    xmin, ymin, xmax, ymax = (float(v) for v in bbox)
    urn = "urn:ogc:def:crs:EPSG::2154"
    return {
        "SERVICE": "WFS",
        "VERSION": "2.0.0",
        "REQUEST": "GetFeature",
        "TYPENAMES": typename,
        "BBOX": f"{xmin!r},{ymin!r},{xmax!r},{ymax!r},{urn}",
        "SRSNAME": urn,
    }


def wfs_hits(call: Call, url: str, typename: str, bbox, label: str, timeout: float) -> int:
    """How many features of `typename` touch `bbox`, as the server counts them."""
    params = {**wfs_params(typename, bbox), "RESULTTYPE": "hits"}
    body = checked_body(http.get(call, url, params, timeout=timeout), typename, label)
    found = _NUMBER_MATCHED.search(body[:4096])
    if found is None:
        raise DataError(
            f"{label} answered a hits request on {typename!r} without numberMatched: "
            f"{excerpt(body)}. Try again later",
            code="E204",
        )
    return int(found.group(1))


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
    """The features of a WFS layer touching `bbox`, one page at a time.

    The total comes first from a `hits` request. `STARTINDEX` moves by `COUNT`, never by
    what arrived, because the server drops the features that miss the box after it pages.
    The loop ends on the total, never on a short page.
    """
    expected = wfs_hits(call, url, typename, bbox, label, timeout)
    if expected == 0:
        return
    seen: set = set()
    start = 0
    empty_run = 0
    while len(seen) < expected:
        extra = {"COUNT": str(page_size), "STARTINDEX": str(start), "SORTBY": sort_by}
        if output_format is not None:
            extra["outputFormat"] = output_format
        if properties is not None:
            extra["PROPERTYNAME"] = ",".join(properties)
        response = http.get(call, url, {**wfs_params(typename, bbox), **extra}, timeout=timeout)
        page = parse_page(checked_body(response, typename, label))
        if page:
            keys = [identify(f) for f in page]
            repeated = len(keys) - len(set(keys) - seen)
            if repeated:
                raise DataError(
                    f"{label} repeated {repeated} features of {typename!r} across pages. "
                    "The paging was not stable, ask again",
                    code="E204",
                )
            seen.update(keys)
            empty_run = 0
            yield page
        else:
            empty_run += 1
            if empty_run >= _MAX_EMPTY_PAGES:
                break
        start += page_size
    if len(seen) != expected:
        raise DataError(
            f"{label} announced {expected} features of {typename!r} in the box and {len(seen)} "
            "arrived. The layer may have been republished between the count and the pages, "
            "ask again",
            code="E204",
        )


# -- BD Topage -------------------------------------------------------------------------------


def _topage_page(body: bytes):
    import io

    import geopandas as gpd

    if not body.lstrip().startswith(b"{"):
        raise DataError(
            f"Sandre WFS answered a GeoJSON page of {TOPAGE_LAYER!r} with something that is not "
            f"a JSON object: {excerpt(body)}. Try again later",
            code="E204",
        )
    page = gpd.read_file(io.BytesIO(body))
    if len(page) and page.crs != LAMBERT93:
        raise DataError(
            f"Sandre WFS sent a page of {TOPAGE_LAYER!r} in {page.crs}, not in {LAMBERT93} as "
            "asked. Its features would be misplaced, so the page is refused. Ask again later",
            code="E204",
        )
    return page


def _topage_features(call: Call, bbox, page_size: int):
    """Every reach touching `bbox`, in Lambert-93, whole (a reach on the edge is not cut)."""
    import geopandas as gpd
    import pandas as pd

    label = "Sandre WFS"
    expected = wfs_hits(call, SANDRE_URL, TOPAGE_LAYER, bbox, label, 300.0)
    if expected == 0:
        return gpd.GeoDataFrame(geometry=[], crs=LAMBERT93)
    frames: list = []
    received = start = empty_run = 0
    while received < expected:
        params = {
            **wfs_params(TOPAGE_LAYER, bbox),
            "STARTINDEX": str(start),
            "COUNT": str(page_size),
            "SORTBY": "gid",
            "OUTPUTFORMAT": "geojson",
        }
        body = checked_body(http.get(call, SANDRE_URL, params, timeout=300.0), TOPAGE_LAYER, label)
        page = _topage_page(body)
        if len(page):
            frames.append(page)
            received += len(page)
            empty_run = 0
        else:
            empty_run += 1
            if empty_run >= _MAX_EMPTY_PAGES:
                break
        start += page_size
    if received != expected:
        raise DataError(
            f"Sandre WFS announced {expected} features of {TOPAGE_LAYER!r} in the box and "
            f"{received} arrived over {start // page_size} pages of {page_size}. The layer may "
            "have been republished between the count and the pages, ask again",
            code="E204",
        )
    frame = gpd.GeoDataFrame(pd.concat(frames, ignore_index=True), crs=frames[0].crs)
    if "gid" in frame.columns:
        ids = [v.item() if hasattr(v, "item") else v for v in frame["gid"]]
        if len(set(ids)) != len(ids):
            raise DataError(
                f"Sandre WFS returned a feature id more than once for {TOPAGE_LAYER!r}. "
                "The pages do not tile the box, ask again",
                code="E204",
            )
    for column in [c for c in frame.columns if c != "geometry" and frame[c].dtype == object]:
        frame[column] = frame[column].where(
            lambda s: s != "", None
        )  # the server writes '' for none
    return frame


def with_permanence(frame) -> tuple[Any, tuple[str, ...]]:
    """Add the `permanence` column read off `PersistanceTH`, and the warnings.

    A value the Sandre vocabulary does not hold is `unknown` and is named in a warning.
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


@source(VARIABLE, "bdtopage", hosts=_no_host, kind="features", period="refused")
def hydrography_bdtopage(spec: HydrographyBdtopage, request: Request, call: Call) -> Loaded:
    notes: list[str] = []

    def fetch(box):
        frame, found = with_permanence(_topage_features(call, box, spec.page_size))
        notes.extend(found)
        return frame

    frame, path = answer(
        VARIABLE, "bdtopage", spec, request, call, LAMBERT93, {"typename": TOPAGE_LAYER}, fetch
    )
    return _loaded([frame], request, spec, (path,), tuple(notes))


# -- EU-Hydro --------------------------------------------------------------------------------


def _arcgis(call: Call, url: str, params: dict) -> dict:
    data = http.get_json(call, url, params, timeout=300.0)
    if not isinstance(data, dict):
        raise DataError(f"EU-Hydro answered nothing at {url}. Check the service", code="E204")
    if "error" in data:
        raise DataError(f"ArcGIS error at {url}: {data['error']}. Check the layer", code="E204")
    return data


def _euhydro_layers(listing: dict, group_name: str) -> list[int]:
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
    if not ids:  # the fallback of the v2: any feature layer named after Strahler
        ids = [
            int(ly["id"])
            for ly in layers
            if ly.get("type") == "Feature Layer" and "Strahler" in (ly.get("name") or "")
        ]
    return sorted(set(ids))


def _euhydro_layer(call: Call, layer: int, box, page_size: int):
    import geopandas as gpd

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
        data = _arcgis(call, f"{EUHYDRO_URL}/{layer}/query", params)
        batch = data.get("features", [])
        features.extend(batch)
        if len(batch) < page_size and not data.get("exceededTransferLimit", False):
            break
        offset += page_size
        if offset > _PAGING_GUARD:
            raise DataError(
                "EU-Hydro paging went past two million features. Narrow the extent", code="E204"
            )
    if not features:
        return gpd.GeoDataFrame(geometry=[], crs=WGS84)
    return gpd.GeoDataFrame.from_features(features, crs=WGS84)


def _euhydro_features(call: Call, box, group_name: str, page_size: int):
    import geopandas as gpd
    import pandas as pd

    layers = _euhydro_layers(_arcgis(call, EUHYDRO_URL, {"f": "pjson"}), group_name)
    names = {
        i: _arcgis(call, f"{EUHYDRO_URL}/{i}", {"f": "pjson"}).get("name", str(i)) for i in layers
    }
    frames = []
    for layer in layers:
        frame = _euhydro_layer(call, layer, box, page_size)
        if not frame.empty:
            frame["layer_id"] = layer
            frame["layer_name"] = names[layer]
            frames.append(frame)
    if not frames:
        return gpd.GeoDataFrame(geometry=[], crs=WGS84)
    return gpd.GeoDataFrame(pd.concat(frames, ignore_index=True), crs=WGS84)


@source(VARIABLE, "euhydro", hosts=_no_host, kind="features", period="refused")
def hydrography_euhydro(spec: HydrographyEuhydro, request: Request, call: Call) -> Loaded:
    frame, path = answer(
        VARIABLE,
        "euhydro",
        spec,
        request,
        call,
        WGS84,
        {"group_name": spec.group_name},
        lambda box: _euhydro_features(call, box, spec.group_name, spec.euhydro_page_size),
    )
    return _loaded([frame], request, spec, (path,))


# -- OpenStreetMap -----------------------------------------------------------------------------


def _osm_features(call: Call, box, types: list[str]):
    import geopandas as gpd
    from shapely.geometry import LineString

    minx, miny, maxx, maxy = box
    clauses = "\n".join(
        f'  way["waterway"="{t}"]({miny},{minx},{maxy},{maxx});\n'
        f'  relation["waterway"="{t}"]({miny},{minx},{maxy},{maxx});'
        for t in types
    )
    query = f"[out:json];\n(\n{clauses}\n);\nout geom;"
    data = http.get_json(call, OVERPASS_URL, {"data": query}, timeout=300.0)
    if not isinstance(data, dict):
        raise DataError("Overpass answered nothing. Try again later", code="E204")
    rows: list[dict] = []
    for element in data.get("elements", []):
        if "geometry" not in element:
            continue
        coords = [(n["lon"], n["lat"]) for n in element["geometry"]]
        if len(coords) < 2:
            continue
        tags = element.get("tags", {})
        kind = tags.get("waterway", "")
        if kind not in types:
            continue
        rows.append(
            {
                "geometry": LineString(coords),
                "id": element["id"],
                "waterway": kind,
                "intermit": 2 if tags.get("intermittent", "no") == "yes" else 1,
            }
        )
    if not rows:
        return gpd.GeoDataFrame(geometry=[], crs=WGS84)
    return gpd.GeoDataFrame(rows, crs=WGS84)


@source(VARIABLE, "osm", hosts=_no_host, kind="features", period="refused")
def hydrography_osm(spec: HydrographyOsm, request: Request, call: Call) -> Loaded:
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


SOURCES = {
    "hydrography_file": hydrography_file,
    "hydrography_url": url_source(VARIABLE, _read),
    "hydrography_bdtopage": hydrography_bdtopage,
    "hydrography_euhydro": hydrography_euhydro,
    "hydrography_osm": hydrography_osm,
}

SECTIONS = {"hydrography": HydrographyData}
