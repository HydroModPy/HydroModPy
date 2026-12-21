"""Crossings sources, [data.crossings]: structures laid across the channels.

A crossing is a road, a railway, a bridge, a weir or a dam. The DEM shows its embankment as
a wall, so the routing needs to know where they are. A source answers one GeoDataFrame in
the fixed columns `kind`, `source`, `name`, `drop_m` and `geometry`. The sources are not
merged here. The services are asked over the box of the request in Lambert-93, and a feature
comes whole (a road that leaves the box is not cut).
"""

from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Annotated, Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from hydromodpy.call import Call
from hydromodpy.errors import DataError, NotFoundError

from .hydrography import LAMBERT93, answer, wfs_pages
from .source import Loaded, Request, UrlOptions, source, url_source

VARIABLE: Final = "crossings"
KINDS: Final = ("road", "railway", "bridge", "weir", "dam", "other")
BDTOPO_URL: Final = "https://data.geopf.fr/wfs/ows"
ROAD_LAYER: Final = "BDTOPO_V3:troncon_de_route"
RAILWAY_LAYER: Final = "BDTOPO_V3:troncon_de_voie_ferree"
ROE_URL: Final = "https://services.sandre.eaufrance.fr/geo/obs"
ROE_LAYER: Final = "sa:ObstEcoul_FXX"
_TIMEOUT_S: Final = 120.0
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

# -- options ---------------------------------------------------------------------------------


class CrossingsFile(BaseModel):
    """A vector file (SHP, GPKG, GeoJSON) or a folder holding one, with a `kind` column.

    `kind` holds one of road, railway, bridge, weir, dam or other. `name` and `drop_m` (the
    drop of a weir or a dam, in m) are read when present.
    """

    model_config = ConfigDict(extra="forbid")

    source: Literal["file"] = "file"
    path: Path = Field(
        description="File or folder. Relative: project folder, workspace:<name> reads data/<variable>/<name>."
    )
    default_crs: str = Field("EPSG:2154", description="CRS of a file that declares none.")


class CrossingsUrl(UrlOptions):
    """A remote crossings file, read as a file once cached."""

    source: Literal["url"] = "url"
    default_crs: str = Field("EPSG:2154", description="CRS of a file that declares none.")


class _Online(BaseModel):
    model_config = ConfigDict(extra="forbid")

    page_size: int = Field(1000, ge=1, description="Features of one WFS page.")
    force_refresh: bool = Field(False, description="Download again instead of reading the cache.")


class CrossingsBdtopo(_Online):
    """Roads and railways of the IGN BD TOPO, from the Geoplateforme WFS.

    A segment above the ground is a bridge, one below it is `other` (a tunnel). Ferries and
    stairs are left out.
    """

    source: Literal["bdtopo"] = "bdtopo"


class CrossingsRoe(_Online):
    """Obstacles to flow of the Sandre ROE (dams, weirs, bridge sills). Existing ones only."""

    source: Literal["roe"] = "roe"


CrossingsSource = Annotated[
    CrossingsFile | CrossingsUrl | CrossingsBdtopo | CrossingsRoe, Field(discriminator="source")
]


class CrossingsData(BaseModel):
    """[data.crossings]. Every source is asked over the same box."""

    model_config = ConfigDict(extra="forbid")

    sources: list[CrossingsSource] = Field(min_length=1, description="At least one source.")
    mask_path: Path | None = Field(
        None,
        description="Mask whose box the services are asked over. A project run fills it.",
    )


# -- the records -----------------------------------------------------------------------------


def build(geometry: list, kind: list, source: str, name: list, drop_m: list, crs: str):
    """The records of one source, columns in the fixed order."""
    import geopandas as gpd

    unknown = sorted(set(kind) - set(KINDS))
    if unknown:
        raise DataError(
            f"crossings kind {unknown} is not one of {list(KINDS)}. Use one", code="E201"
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
    if column not in frame.columns:
        return [""] * len(frame)
    return ["" if v is None or v != v else str(v) for v in frame[column]]


def _numbers(frame, column: str) -> list[float]:
    if column not in frame.columns:
        return [float("nan")] * len(frame)
    import pandas as pd

    return pd.to_numeric(frame[column], errors="coerce").astype(float).tolist()


def _vector_file(path: Path) -> Path:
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
            f"crossings file {path} is not a vector file. Use GPKG, SHP or GeoJSON", code="E201"
        )
    return path


def _read(spec: Any, request: Request, call: Call) -> Loaded:
    """The records of a file. The url source reads the cached file through this function."""
    import geopandas as gpd

    path = _vector_file(call.data_root / spec.path)
    frame = gpd.read_file(path)
    if "kind" not in frame.columns:
        raise DataError(
            f"crossings file {path} has no 'kind' column. Add one holding {list(KINDS)}",
            code="E201",
        )
    kind = frame["kind"].astype(str).str.strip().str.lower().tolist()
    unknown = sorted({k for k in kind if k not in KINDS})
    if unknown:
        raise DataError(
            f"crossings file {path}: 'kind' value(s) {unknown} are not allowed. Use {list(KINDS)}",
            code="E201",
        )
    if frame.crs is None:
        frame = frame.set_crs(str(spec.default_crs))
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


def _no_host(spec: Any) -> tuple[str, ...]:
    """A cached answer needs no host. The client checks the host of a miss."""
    return ()


# -- BD TOPO ---------------------------------------------------------------------------------


def _line(feature: dict):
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
    for key in keys:
        value = props.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _bdtopo_records(call: Call, box, page_size: int):
    """The roads then the railways touching `box` as records, EPSG:2154."""
    geometry: list = []
    kind: list = []
    name: list = []
    for typename, layer_kind, names in (
        (ROAD_LAYER, "road", _ROAD_NAMES),
        (RAILWAY_LAYER, "railway", _RAILWAY_NAMES),
    ):
        pages = wfs_pages(
            call,
            BDTOPO_URL,
            typename,
            box,
            page_size=page_size,
            sort_by="cleabs",
            parse_page=lambda body: list(json.loads(body).get("features", [])),
            identify=lambda feature: feature.get("id"),
            label="WFS",
            timeout=_TIMEOUT_S,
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


@source(VARIABLE, "bdtopo", hosts=_no_host, kind="features", period="refused")
def crossings_bdtopo(spec: CrossingsBdtopo, request: Request, call: Call) -> Loaded:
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


# -- ROE -------------------------------------------------------------------------------------


def _roe_page(body: bytes) -> list[dict]:
    """The obstacles of one GML page as plain rows, point included."""
    root = ET.fromstring(body)
    rows: list[dict] = []
    for member in root.iter(f"{_SA}ObstEcoul_FXX"):
        row = {c.tag.removeprefix(_SA): (c.text or "").strip() for c in member}
        row["id"] = member.get(f"{_GML}id", "")
        position = member.find(f".//{_GML}Point/{_GML}pos")
        if position is None or not position.text:
            raise DataError(
                f"ROE obstacle {row['id']!r} has no gml:Point, and the layer holds points only. "
                "The layer changed: check the service",
                code="E204",
            )
        x, y = (float(v) for v in re.split(r"\s+", position.text.strip())[:2])
        row["point"] = (x, y)
        rows.append(row)
    return rows


def roe_kind(code: str | None) -> str:
    """`dam`, `weir` or `other` from a `CdTypeOuvrage` code (its first two levels)."""
    head = ".".join(str(code or "").strip().split(".")[:2])
    return {"1.1": "dam", "1.2": "weir", "1.4": "weir"}.get(head, "other")


def _number(text: str | None) -> float:
    try:
        return float(str(text).strip())
    except ValueError:
        return float("nan")


def _roe_records(call: Call, box, page_size: int):
    from shapely.geometry import Point

    geometry: list = []
    kind: list = []
    name: list = []
    drop: list = []
    pages = wfs_pages(
        call,
        ROE_URL,
        ROE_LAYER,
        box,
        page_size=page_size,
        sort_by="gid",
        parse_page=_roe_page,
        identify=lambda row: row["id"],
        label="WFS",
        timeout=_TIMEOUT_S,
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


@source(VARIABLE, "roe", hosts=_no_host, kind="features", period="refused")
def crossings_roe(spec: CrossingsRoe, request: Request, call: Call) -> Loaded:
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


SOURCES = {
    "crossings_file": crossings_file,
    "crossings_url": url_source(VARIABLE, _read),
    "crossings_bdtopo": crossings_bdtopo,
    "crossings_roe": crossings_roe,
}

SECTIONS = {"crossings": CrossingsData}
