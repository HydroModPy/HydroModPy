"""French departments and regions: which ones a box touches, and the spelling of their names.

The departments come from `departement.gpkg` beside this file (IGN ADMIN EXPRESS COG
CARTO, Licence Ouverte 2.0, simplified to 500 m, EPSG:2154). Nothing here reaches the
network.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Iterable, Sequence
from pathlib import Path

from hydromodpy.errors import ConfigError, DataError

# %% constants
BUNDLED_GPKG = Path(__file__).parent / "departement.gpkg"

REGIONS: dict[str, str] = {
    "01": "Guadeloupe",
    "02": "Martinique",
    "03": "Guyane",
    "04": "La-Reunion",
    "06": "Mayotte",
    "11": "Ile-de-France",
    "24": "Centre-Val-de-Loire",
    "27": "Bourgogne-Franche-Comte",
    "28": "Normandie",
    "32": "Hauts-de-France",
    "44": "Grand-Est",
    "52": "Pays-de-la-Loire",
    "53": "Bretagne",
    "75": "Nouvelle-Aquitaine",
    "76": "Occitanie",
    "84": "Auvergne-Rhone-Alpes",
    "93": "Provence-Alpes-Cote-d-Azur",
    "94": "Corse",
}
"""INSEE region code to canonical label."""

_REGION_ALIASES = {"reunion": "04"}


# %% regions
def region_key(value: str) -> str:
    """A region label as a lower case ASCII key, words joined by one dash.

    Parameters
    ----------
    value : str
        Name of a region. Set in `data.france.region_code`.

    Returns
    -------
    str
        The key.
    """
    ascii_text = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii")
    text = "".join(c.lower() if c.isalnum() else "-" for c in ascii_text.replace("'", " "))
    return "-".join(part for part in text.split("-") if part)


def region_code(region: str) -> str:
    """The INSEE code of a region label or code.

    Parameters
    ----------
    region : str
        Name or INSEE code of a region. Set in `data.france.departments_in_regions` or
        `data.france.validate_regions`.

    Returns
    -------
    str
        Two-digit INSEE code.

    Raises
    ------
    ConfigError
        When the region is unknown.
    """
    text = str(region).strip()
    keys = {region_key(label): code for code, label in REGIONS.items()} | _REGION_ALIASES
    code = text.zfill(2) if text.isdigit() else keys.get(region_key(text))
    if code not in REGIONS:
        raise ConfigError(
            f"unknown French region {region!r}. Use one of: {', '.join(sorted(REGIONS.values()))}",
            code="E101",
        )
    return code


def validate_regions(regions: Iterable[str]) -> list[str]:
    """The canonical labels of the regions, each once, in the order given.

    Parameters
    ----------
    regions : Iterable[str]
        Names or codes of regions.

    Returns
    -------
    list[str]
        Canonical labels.
    """
    codes = dict.fromkeys(region_code(r) for r in regions)
    return [REGIONS[code] for code in codes]


# %% departments
def department_code(code: str) -> str:
    """A department code on three characters: `35` gives `035`, `2A` gives `02A`.

    Parameters
    ----------
    code : str
        Code of a department.

    Returns
    -------
    str
        The code on three characters.
    """
    text = str(code).strip().upper()
    if text in ("2A", "2B"):
        return f"0{text}"
    return text.zfill(3) if text.isdigit() else text


def _departments():
    """Read the departments of the bundled file.

    Returns
    -------
    geopandas.GeoDataFrame
        One row per department, in EPSG:2154.
    """
    import geopandas as gpd

    departments = gpd.read_file(str(BUNDLED_GPKG))
    if departments.crs is not None and departments.crs.to_epsg() != 2154:
        departments = departments.to_crs("EPSG:2154")
    return departments


def _code_column(frame) -> str:
    """Find the column of the department codes.

    Parameters
    ----------
    frame : geopandas.GeoDataFrame
        Department table, from `data.france._departments`.

    Returns
    -------
    str
        Name of the column.

    Raises
    ------
    DataError
        When no known code column is found.
    """
    for name in ("code_insee", "code", "code_dept", "CODE_DEPT", "INSEE_DEP"):
        if name in frame.columns:
            return name
    raise DataError(
        f"the department file has no code column, it holds {list(frame.columns)}. Restore hydromodpy/data/departement.gpkg",
        code="E202",
    )


def _hit_codes(frame, mask) -> list[str]:
    """List the codes of the selected departments.

    Parameters
    ----------
    frame : geopandas.GeoDataFrame
        Department table, from `data.france._departments`.
    mask : pandas.Series of bool
        Rows to keep. Set in `data.france.departments_in_bbox` or
        `data.france.departments_in_regions`.

    Returns
    -------
    list[str]
        Sorted three-character codes, each once.
    """
    hit = frame.loc[mask]
    return sorted({department_code(str(c).strip()) for c in hit[_code_column(hit)]})


def departments_in_bbox(bbox: tuple[float, float, float, float]) -> list[str]:
    """Sorted three character codes of the departments that touch a box in EPSG:2154.

    Parameters
    ----------
    bbox : tuple[float, float, float, float]
        Box (xmin, ymin, xmax, ymax) in EPSG:2154, in m.

    Returns
    -------
    list[str]
        Codes of the departments.
    """
    from shapely.geometry import box

    frame = _departments()
    ok = frame.geometry.notna() & (~frame.geometry.is_empty)
    return _hit_codes(frame, ok & frame.geometry.intersects(box(*bbox)))


def departments_in_regions(regions: Sequence[str]) -> list[str]:
    """Sorted three character codes of the departments of the regions.

    Parameters
    ----------
    regions : Sequence[str]
        Names or codes of regions. From `DemBdAlti.regions`.

    Returns
    -------
    list[str]
        Codes of the departments.

    Raises
    ------
    DataError
        When the file has no region column or no department matches.
    """
    codes = {region_code(r) for r in regions}
    frame = _departments()
    if "code_insee_de_la_region" not in frame.columns:
        raise DataError(
            "the department file has no region column. Restore hydromodpy/data/departement.gpkg",
            code="E202",
        )
    hit = frame.loc[frame["code_insee_de_la_region"].astype(str).str.strip().isin(codes)]
    if hit.empty:
        raise DataError(f"no French department found for the regions {list(regions)}", code="E207")
    return _hit_codes(frame, frame.index.isin(hit.index))


def department_geometry(departments: Sequence[str]):
    """The union of the departments, as one shapely geometry in EPSG:2154.

    Parameters
    ----------
    departments : Sequence[str]
        Codes of departments. From `data.france.departments_in_bbox`.

    Returns
    -------
    shapely geometry
        Union of the departments.

    Raises
    ------
    DataError
        When no department matches.
    """
    wanted = {department_code(d) for d in departments}
    frame = _departments()
    codes = frame[_code_column(frame)].astype(str).map(department_code)
    hit = frame.loc[codes.isin(wanted)]
    if hit.empty:
        raise DataError(
            f"no French department found for the codes {list(departments)}", code="E207"
        )
    shapes = hit.geometry[hit.geometry.notna() & (~hit.geometry.is_empty)]
    return shapes.union_all() if hasattr(shapes, "union_all") else shapes.unary_union


def bbox_2154(bbox: Sequence[float], crs: str | None = None) -> tuple[float, float, float, float]:
    """A box in `crs` as a box in EPSG:2154 (the envelope of its edges). No `crs` is EPSG:2154.

    Parameters
    ----------
    bbox : Sequence[float]
        Box (xmin, ymin, xmax, ymax) in `crs`.
    crs : str | None, optional
        CRS of the box, None for EPSG:2154.

    Returns
    -------
    xmin : float
        West edge in EPSG:2154, in m.
    ymin : float
        South edge, in m.
    xmax : float
        East edge, in m.
    ymax : float
        North edge, in m.

    Raises
    ------
    DataError
        When the box has no image in EPSG:2154.
    """
    box = tuple(float(v) for v in bbox)
    if crs is None:
        return box
    import math

    from pyproj import CRS, Transformer

    src, dst = CRS.from_user_input(crs), CRS.from_user_input("EPSG:2154")
    if src.equals(dst):
        return box
    out = Transformer.from_crs(src, dst, always_xy=True).transform_bounds(*box)
    if not all(math.isfinite(v) for v in out):
        raise DataError(f"the box {box} in {crs} has no image in EPSG:2154", code="E207")
    return tuple(out)
