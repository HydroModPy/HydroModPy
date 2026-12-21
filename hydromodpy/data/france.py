"""French departments and regions: which ones a box touches, and the spelling of their names.

The departments come from `departement.gpkg` beside this file (IGN ADMIN EXPRESS COG
CARTO, Licence Ouverte 2.0, simplified to 500 m, EPSG:2154). Nothing here reaches the
network. v2: catchment/administrative/france.py and regions.py.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Iterable, Sequence
from pathlib import Path

from hydromodpy.errors import ConfigError, DataError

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


def region_key(value: str) -> str:
    """A region label as a lower case ASCII key, words joined by one dash."""
    ascii_text = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii")
    text = "".join(c.lower() if c.isalnum() else "-" for c in ascii_text.replace("'", " "))
    return "-".join(part for part in text.split("-") if part)


def region_code(region: str) -> str:
    """The INSEE code of a region label or code."""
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
    """The canonical labels of the regions, each once, in the order given."""
    codes = dict.fromkeys(region_code(r) for r in regions)
    return [REGIONS[code] for code in codes]


def department_code(code: str) -> str:
    """A department code on three characters: `35` gives `035`, `2A` gives `02A`."""
    text = str(code).strip().upper()
    if text in ("2A", "2B"):
        return f"0{text}"
    return text.zfill(3) if text.isdigit() else text


def _departments():
    import geopandas as gpd

    departments = gpd.read_file(str(BUNDLED_GPKG))
    if departments.crs is not None and departments.crs.to_epsg() != 2154:
        departments = departments.to_crs("EPSG:2154")
    return departments


def _code_column(frame) -> str:
    for name in ("code_insee", "code", "code_dept", "CODE_DEPT", "INSEE_DEP"):
        if name in frame.columns:
            return name
    raise DataError(
        f"the department file has no code column, it holds {list(frame.columns)}. "
        "Restore hydromodpy/data/departement.gpkg",
        code="E202",
    )


def departments_in_bbox(bbox: tuple[float, float, float, float]) -> list[str]:
    """Sorted three character codes of the departments that touch a box in EPSG:2154."""
    from shapely.geometry import box

    frame = _departments()
    ok = frame.geometry.notna() & (~frame.geometry.is_empty)
    hit = frame.loc[ok & frame.geometry.intersects(box(*bbox))]
    return sorted({department_code(str(c).strip()) for c in hit[_code_column(hit)]})


def departments_in_regions(regions: Sequence[str]) -> list[str]:
    """Sorted three character codes of the departments of the regions."""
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
    return sorted({department_code(str(c)) for c in hit[_code_column(hit)]})


def department_geometry(departments: Sequence[str]):
    """The union of the departments, as one shapely geometry in EPSG:2154."""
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
    """A box in `crs` as a box in EPSG:2154 (the envelope of its edges). No `crs` is EPSG:2154."""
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
