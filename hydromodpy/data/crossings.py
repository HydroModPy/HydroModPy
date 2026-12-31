"""Crossings sources, [data.crossings]: structures laid across the channels.

A crossing is a road, a railway, a bridge, a weir or a dam: the DEM shows its embankment as a
wall, so the routing needs to know where they are. A source answers one GeoDataFrame in the
fixed columns `kind`, `source`, `name`, `drop_m`, `geometry`. The services are asked over
the box of the request in Lambert-93, and a feature comes whole.
"""

from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Annotated, Any, ClassVar, Final, Literal

from pydantic import Field

from hydromodpy.call import Call
from hydromodpy.errors import DataError, NotFoundError
from hydromodpy.options import user

from . import http
from .hydrography import LAMBERT93, answer, wfs_pages
from .source import (
    CrsOptions,
    DataSection,
    Loaded,
    Request,
    UrlOptions,
    WfsPaging,
    source,
    url_source,
)

# %% constants
VARIABLE: Final = "crossings"
KINDS: Final = ("road", "railway", "bridge", "weir", "dam", "other")
ROAD_LAYER: Final = "BDTOPO_V3:troncon_de_route"
RAILWAY_LAYER: Final = "BDTOPO_V3:troncon_de_voie_ferree"
ROE_LAYER: Final = "sa:ObstEcoul_FXX"
_NOT_A_STRUCTURE: Final = ("escalier", "bac ")
"""Road `nature` prefixes (lower case) that lay nothing across a channel."""
_ROAD_NAMES: Final = (
    "nom_collaboratif_gauche",
    "nom_collaboratif_droite",
    "cpx_toponyme_route_nommee",
)
_RAILWAY_NAMES: Final = ("cpx_toponyme",)
_PROPERTIES: Final = {
    ROAD_LAYER: (
        "geometrie",
        "position_par_rapport_au_sol",
        "etat_de_l_objet",
        "fictif",
        "nature",
        *_ROAD_NAMES,
    ),
    RAILWAY_LAYER: ("geometrie", "position_par_rapport_au_sol", "etat_de_l_objet", *_RAILWAY_NAMES),
}
_SA: Final = "{http://xml.sandre.eaufrance.fr/}"
_GML: Final = "{http://www.opengis.net/gml/3.2}"


# %% options
class CrossingsFile(CrsOptions):
    """A vector file (SHP, GPKG, GeoJSON) or a folder holding one, with a `kind` column."""

    source: Literal["file"] = "file"
    path: Path = Field(
        examples=["data:crossings/structures.gpkg"],
        description="File or folder, relative to the project file, or data:<path>.",
    )


class CrossingsUrl(UrlOptions, CrsOptions):
    """A crossings file at a URL, downloaded once into the data cache."""

    source: Literal["url"] = "url"


class CrossingsBdtopo(WfsPaging):
    """Roads and railways of the IGN BD TOPO, from the Geoplateforme WFS."""

    source: Literal["bdtopo"] = "bdtopo"


class CrossingsRoe(WfsPaging):
    """Obstacles to flow of the Sandre ROE (dams, weirs, bridge sills). Existing ones only."""

    source: Literal["roe"] = "roe"


CrossingsSource = Annotated[
    CrossingsFile | CrossingsUrl | CrossingsBdtopo | CrossingsRoe, Field(discriminator="source")
]


class CrossingsData(DataSection):
    """[data.crossings]: the sources of the structures laid across the channels."""

    variable: ClassVar[str] = "crossings"
    sources: list[CrossingsSource] = Field(
        min_length=1,
        examples=[[{"source": "bdtopo"}, {"source": "roe"}]],
        description="Where the roads, railways, bridges, weirs and dams come from.",
    )
    mask: Path | None = user(
        None,
        unset="the watershed",
        examples=["data:masks/area.gpkg"],
        description="Polygon or raster whose box the services are asked over.",
    )


# %% shared by the sources
def build(geometry: list, kind: list, source: str, name: list, drop_m: list, crs: str):
    """One GeoDataFrame in the fixed columns `kind`, `source`, `name`, `drop_m`, `geometry`.

    Parameters
    ----------
    geometry : list
        Shapely geometry of each structure.
    kind : list
        Kind of each structure, one of `KINDS`.
    source : str
        Name of the source, repeated on every row.
    name : list
        Name of each structure, empty when unknown.
    drop_m : list
        Drop height of each structure in m, NaN when unknown.
    crs : str
        CRS of the geometries.

    Returns
    -------
    geopandas.GeoDataFrame
        Crossing records, one row per structure.

    Raises
    ------
    DataError
        When a kind is not one of `KINDS`.
    """
    import geopandas as gpd

    unknown = sorted(set(kind) - set(KINDS))
    if unknown:
        raise DataError(
            f"crossings kind {unknown} is not one of {list(KINDS)}. Fix the 'kind' column",
            code="E201",
        )
    return gpd.GeoDataFrame(
        {
            "kind": kind,
            "source": [source] * len(kind),
            "name": name,
            "drop_m": [float(v) for v in drop_m],
        },
        geometry=geometry,
        crs=crs,
    )


def _text(frame, column: str) -> list[str]:
    """The strings of a column, empty where the column is missing or the value is null.

    Parameters
    ----------
    frame : geopandas.GeoDataFrame
        Table read from a vector file. Set in `data.crossings._read`.
    column : str
        Name of the column.

    Returns
    -------
    list[str]
        One string per row.
    """
    if column not in frame.columns:
        return [""] * len(frame)
    return ["" if v is None or v != v else str(v) for v in frame[column]]


def _numbers(frame, column: str) -> list[float]:
    """The numbers of a column, NaN where the column is missing or the value is not one.

    Parameters
    ----------
    frame : geopandas.GeoDataFrame
        Table read from a vector file. Set in `data.crossings._read`.
    column : str
        Name of the column.

    Returns
    -------
    list[float]
        One number per row.
    """
    if column not in frame.columns:
        return [float("nan")] * len(frame)
    import pandas as pd

    return pd.to_numeric(frame[column], errors="coerce").astype(float).tolist()


# %% source: file
def _vector_file(path: Path) -> Path:
    """The vector file a `path` names: itself, or the first one of a folder.

    Parameters
    ----------
    path : Path
        Vector file, or folder holding one. Set in `data.crossings._read`.

    Returns
    -------
    Path
        Path of the vector file.

    Raises
    ------
    DataError
        When the folder holds no vector file, or the file is of another format.
    NotFoundError
        When the path does not exist.
    """
    if not path.exists():
        raise NotFoundError(f"crossings path {path} does not exist. Check the path", code="E211")
    if path.is_dir():
        for pattern in ("*.gpkg", "*.shp", "*.geojson"):
            for found in sorted(path.glob(pattern)):
                stem = found.stem.upper()
                if stem != "EXAMPLE" and "_CUSTOM_EXAMPLE" not in stem:
                    return found
        raise DataError(f"crossings folder {path} holds no vector file. Add one", code="E201")
    if path.suffix.lower() not in (".gpkg", ".shp", ".geojson"):
        raise DataError(
            f"crossings file {path} is not a vector file (gpkg, shp, geojson). Give a vector file",
            code="E201",
        )
    return path


def _read(spec: Any, request: Request, call: Call) -> Loaded:
    """The records of a file. The url source reads the cached file through this function.

    Parameters
    ----------
    spec : Any
        Path and CRS of the file, from `[data.crossings]`.
    request : Request
        Request of the source, not used.
    call : Call
        Its root resolves a relative path.

    Returns
    -------
    Loaded
        Crossing records and the file read. Empty geometries are dropped, a file without CRS is read
        in `spec.crs` or Lambert-93.

    Raises
    ------
    DataError
        When the file has no `kind` column or an unknown kind.
    """
    import geopandas as gpd

    path = _vector_file(spec.path if spec.path.is_absolute() else call.root / spec.path)
    frame = gpd.read_file(path)
    if "kind" not in frame.columns:
        raise DataError(
            f"crossings file {path} has no 'kind' column, which holds {list(KINDS)}. "
            "Add the column",
            code="E201",
        )
    kind = frame["kind"].astype(str).str.strip().str.lower().tolist()
    if frame.crs is None:
        frame = frame.set_crs(str(spec.crs or LAMBERT93))
    keep = ~(frame.geometry.isna() | frame.geometry.is_empty)
    frame = frame[keep.to_numpy()]
    kind = [k for k, kept in zip(kind, keep.to_numpy(), strict=True) if kept]
    records = build(
        frame.geometry.tolist(),
        kind,
        "file",
        _text(frame, "name"),
        _numbers(frame, "drop_m"),
        str(frame.crs),
    )
    return Loaded(variable=VARIABLE, features=records, files=(path,))


crossings_file = source(VARIABLE, "file", kind="files")(_read)


# %% source: BD TOPO
def _line(feature: dict):
    """The 2D line of a feature, or None when it holds no line.

    Parameters
    ----------
    feature : dict
        GeoJSON feature of the WFS. Set in `data.crossings._bdtopo_records`.

    Returns
    -------
    shapely geometry
        LineString or MultiLineString without z, or None.
    """
    from shapely import force_2d
    from shapely.geometry import shape

    raw = feature.get("geometry")
    if not raw:
        return None
    geometry = shape(raw)
    if geometry.is_empty or geometry.geom_type not in ("LineString", "MultiLineString"):
        return None
    return force_2d(geometry)


def _is_a_structure(props: dict, layer_kind: str) -> bool:
    """Whether a BD TOPO segment really lays something across a channel.

    Parameters
    ----------
    props : dict
        Properties of the BD TOPO feature. Set in `data.crossings._bdtopo_records`.
    layer_kind : str
        Kind of its layer, `road` or `railway`. Set in `data.crossings._bdtopo_records`.

    Returns
    -------
    bool
        False for a segment out of service, fictitious, or a stair or ferry road.
    """
    state = props.get("etat_de_l_objet")
    if state is not None and str(state).strip().lower() != "en service":
        return False
    if props.get("fictif") is True:
        return False
    if layer_kind == "road":
        nature = str(props.get("nature") or "").strip().lower()
        if nature.startswith(_NOT_A_STRUCTURE):
            return False
    return True


def _kind(layer_kind: str, position: Any) -> str:
    """A segment above the ground is a bridge, below it a tunnel (`other`), else its layer kind.

    Parameters
    ----------
    layer_kind : str
        Kind of the layer, `road` or `railway`. Set in `data.crossings._bdtopo_records`.
    position : Any
        Level of the segment above or below the ground, from the BD TOPO feature. Set in
        `data.crossings._bdtopo_records`.

    Returns
    -------
    str
        Kind of the structure.
    """
    try:
        level = int(str(position).strip())
    except ValueError:
        return layer_kind
    if level > 0:
        return "bridge"
    if level < 0:
        return "other"
    return layer_kind


def _first_text(props: dict, keys: tuple[str, ...]) -> str:
    """The first non-empty string of `props` among `keys`.

    Parameters
    ----------
    props : dict
        Properties of a feature. Set in `data.crossings._bdtopo_records`.
    keys : tuple[str, ...]
        Property names, in order of preference. Set in `data.crossings._bdtopo_records`.

    Returns
    -------
    str
        The string without surrounding spaces, or "".
    """
    for key in keys:
        value = props.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _bdtopo_records(call: Call, box, page_size: int):
    """The roads then the railways touching `box` as records, EPSG:2154.

    Parameters
    ----------
    call : Call
        Bounds, network numbers and addresses of the requests.
    box : tuple of float
        Box (xmin, ymin, xmax, ymax) in Lambert-93, in m.
    page_size : int
        Features asked in one WFS page, from `[data.crossings]`.

    Returns
    -------
    geopandas.GeoDataFrame
        Crossing records of the roads and railways.
    """
    network = http.network_of(call)
    geometry: list = []
    kind: list = []
    name: list = []
    for typename, layer_kind, names in (
        (ROAD_LAYER, "road", _ROAD_NAMES),
        (RAILWAY_LAYER, "railway", _RAILWAY_NAMES),
    ):
        pages = wfs_pages(
            call,
            network.addresses.geoplateforme_wfs,
            typename,
            box,
            page_size=page_size,
            sort_by="cleabs",
            parse_page=lambda body: list(json.loads(body).get("features", [])),
            identify=lambda feature: feature.get("id"),
            label="WFS",
            timeout=network.crossing_time_limit,
            output_format="application/json",
            properties=_PROPERTIES[typename],
        )
        for page in pages:
            for feature in page:
                line = _line(feature)
                props = feature.get("properties") or {}
                if line is None or not _is_a_structure(props, layer_kind):
                    continue
                geometry.append(line)
                kind.append(_kind(layer_kind, props.get("position_par_rapport_au_sol")))
                name.append(_first_text(props, names))
    return build(geometry, kind, "bdtopo", name, [float("nan")] * len(kind), LAMBERT93)


@source(VARIABLE, "bdtopo", kind="features", period="refused", license="etalab-2.0")
def crossings_bdtopo(spec: CrossingsBdtopo, request: Request, call: Call) -> Loaded:
    """The roads and railways of the BD TOPO over the box, as crossing records.

    Parameters
    ----------
    spec : CrossingsBdtopo
        Entry `bdtopo` of `[data.crossings]`.
    request : Request
        Box and CRS asked.
    call : Call
        Bounds, network numbers and data folder of the run.

    Returns
    -------
    Loaded
        Crossing records and the cached file.
    """
    frame, path = answer(
        VARIABLE,
        "bdtopo",
        spec,
        request,
        call,
        LAMBERT93,
        {},
        lambda box: _bdtopo_records(call, box, spec.page_size),
    )
    return Loaded(variable=VARIABLE, features=frame, files=(path,))


# %% source: ROE
def _roe_page(body: bytes) -> list[dict]:
    """One WFS page of the ROE as plain rows, with the point of each obstacle.

    Parameters
    ----------
    body : bytes
        XML of one WFS answer.

    Returns
    -------
    list[dict]
        One row per obstacle, with its `id` and its `point` (x, y).

    Raises
    ------
    DataError
        When an obstacle has no point.
    """
    root = ET.fromstring(body)
    rows: list[dict] = []
    for member in root.iter(f"{_SA}ObstEcoul_FXX"):
        row = {c.tag.removeprefix(_SA): (c.text or "").strip() for c in member}
        row["id"] = member.get(f"{_GML}id", "")
        position = member.find(f".//{_GML}Point/{_GML}pos")
        if position is None or not position.text:
            raise DataError(
                "the ROE sent an obstacle with no point. The layer changed: check the service",
                code="E204",
            )
        x, y = (float(v) for v in re.split(r"\s+", position.text.strip())[:2])
        row["point"] = (x, y)
        rows.append(row)
    return rows


def roe_kind(code: str | None) -> str:
    """`dam`, `weir` or `other` from a `CdTypeOuvrage` code (its first two levels).

    Parameters
    ----------
    code : str | None
        Code of the ROE, None for unknown. Set in `data.crossings._roe_records`.

    Returns
    -------
    str
        Kind of the structure.
    """
    head = ".".join(str(code or "").strip().split(".")[:2])
    return {"1.1": "dam", "1.2": "weir", "1.4": "weir"}.get(head, "other")


def _number(text: str | None) -> float:
    """A text as a float, NaN when it is none.

    Parameters
    ----------
    text : str | None
        Text of a number, or None. Set in `data.crossings._roe_records`.

    Returns
    -------
    float
        The number, or NaN.
    """
    try:
        return float(str(text).strip())
    except ValueError:
        return float("nan")


def _roe_records(call: Call, box, page_size: int):
    """The existing obstacles of the ROE touching `box`, as crossing records.

    Parameters
    ----------
    call : Call
        Bounds, network numbers and addresses of the requests.
    box : tuple of float
        Box (xmin, ymin, xmax, ymax) in Lambert-93, in m.
    page_size : int
        Features asked in one WFS page, from `[data.crossings]`.

    Returns
    -------
    geopandas.GeoDataFrame
        Crossing records of the existing obstacles.
    """
    from shapely.geometry import Point

    geometry: list = []
    kind: list = []
    name: list = []
    drop: list = []
    network = http.network_of(call)
    pages = wfs_pages(
        call,
        network.addresses.sandre_obstacles,
        ROE_LAYER,
        box,
        page_size=page_size,
        sort_by="gid",
        parse_page=_roe_page,
        identify=lambda row: row["id"],
        label="WFS",
        timeout=network.crossing_time_limit,
    )
    for page in pages:
        for row in page:
            if row.get("LbEtOuvrage", "").strip().lower() != "existant":
                continue
            geometry.append(Point(*row["point"]))
            kind.append(roe_kind(row.get("CdTypeOuvrage")))
            name.append(row.get("NomPrincipalObstEcoul", ""))
            drop.append(_number(row.get("HautChutEtObstEcoul")))
    return build(geometry, kind, "roe", name, drop, LAMBERT93)


@source(VARIABLE, "roe", kind="features", period="refused", license="etalab-2.0")
def crossings_roe(spec: CrossingsRoe, request: Request, call: Call) -> Loaded:
    """The existing obstacles of the ROE over the box, as crossing records.

    Parameters
    ----------
    spec : CrossingsRoe
        Entry `roe` of `[data.crossings]`.
    request : Request
        Box and CRS asked.
    call : Call
        Bounds, network numbers and data folder of the run.

    Returns
    -------
    Loaded
        Crossing records and the cached file.
    """
    frame, path = answer(
        VARIABLE,
        "roe",
        spec,
        request,
        call,
        LAMBERT93,
        {},
        lambda box: _roe_records(call, box, spec.page_size),
    )
    return Loaded(variable=VARIABLE, features=frame, files=(path,))


# %% registry
SOURCES = {
    "crossings_file": crossings_file,
    "crossings_url": url_source(VARIABLE, _read),
    "crossings_bdtopo": crossings_bdtopo,
    "crossings_roe": crossings_roe,
}

SECTIONS = {"crossings": CrossingsData}
