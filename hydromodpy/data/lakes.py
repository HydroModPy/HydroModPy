"""Lake data: footprint, stage-volume-area table, bed raster, and four observed series.

Geometry, bathymetry and abacus are files or urls read in place. Levels, inflow, outflow and
withdrawal are folders of chronicles whose station id is the lake id. The `lake_*` matchers
pair what was loaded with the lake ids of the flow section; an abacus travels in `features`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from hydromodpy.call import Call
from hydromodpy.errors import DataError
from hydromodpy.terrain.dem import Raster

from .chronicles import read_chronicles
from .rasters import crs_of_a_user_file, read_user_raster, user_path
from .source import INTERNAL_UNIT, Loaded, Request, UrlOptions, source, url_source
from .stations import StationFile

DEFAULT_CRS = "EPSG:2154"
_CRS_DOC = "CRS of a file that declares none. Only a written value is used."


class _Entry(BaseModel):
    """The base of every lake source entry."""

    model_config = ConfigDict(extra="forbid")


class _Section(_Entry):
    """A lake section. `refused` maps a key that no step read to the reason it is refused."""

    refused: ClassVar[Mapping[str, str]] = {}

    @model_validator(mode="before")
    @classmethod
    def _refuse_keys(cls, data: Any) -> Any:
        if isinstance(data, Mapping):
            for key, why in cls.refused.items():
                if key in data:
                    raise ValueError(f"'{key}' is refused: {why}")
        return data


class LakeGeometryFile(_Entry):
    """A lake footprint (polygons, and the dam line or outlet points) as SHP, GPKG or GeoJSON."""

    source: Literal["file"] = "file"
    path: Path = Field(
        description="Vector file. Relative: project folder, workspace:<name> reads "
        "data/lake_geometry/<name>."
    )
    default_crs: str = Field(DEFAULT_CRS, description=_CRS_DOC)


class LakeGeometryUrl(UrlOptions):
    """A lake footprint at a URL, downloaded once into the data cache."""

    model_config = ConfigDict(extra="forbid")
    source: Literal["url"] = "url"


class LakeGeometryData(_Section):
    """[data.lake_geometry]: the footprint sources."""

    refused = {
        "id": (
            "no step read the name of the lake-geometry field. Each lake is named by the "
            "lake_id of its table under flow.sinks_sources.lakes."
        )
    }
    sources: list[Annotated[LakeGeometryFile | LakeGeometryUrl, Field(discriminator="source")]] = (
        Field(min_length=1, description="At least one lake-geometry data source.")
    )


def read_geometry(spec: Any, request: Request, call: Call) -> Loaded:
    """The polygons of a vector file, in the CRS of the file."""
    import geopandas as gpd

    path = user_path("lake_geometry", spec, call)
    frame = gpd.read_file(path)
    if frame.empty:
        raise DataError(
            f"lake_geometry: {path} holds no polygon. Give a file with a lake footprint",
            code="E201",
        )
    crs = crs_of_a_user_file(frame.crs, spec, path=path, variable="lake_geometry")
    if frame.crs is None:
        frame = frame.set_crs(crs)
    return Loaded(variable="lake_geometry", features=frame, files=(path,))


lake_geometry_file = source("lake_geometry", "file", kind="files")(read_geometry)


class LakeBathymetryFile(_Entry):
    """A lake bed raster (GeoTIFF, ASC), used when a lake enables bed reconstruction."""

    source: Literal["file"] = "file"
    path: Path = Field(
        description="Raster file. Relative: project folder, workspace:<name> reads "
        "data/lake_bathymetry/<name>."
    )
    default_crs: str = Field(DEFAULT_CRS, description=_CRS_DOC)


class LakeBathymetryUrl(UrlOptions):
    """A lake bed raster at a URL, downloaded once into the data cache."""

    model_config = ConfigDict(extra="forbid")
    source: Literal["url"] = "url"


class LakeBathymetryData(_Section):
    """[data.lake_bathymetry]: the bed raster sources."""

    refused = {
        "id": (
            "no step read the name of the lake-bathymetry field. Each lake is named by the "
            "lake_id of its table under flow.sinks_sources.lakes."
        )
    }
    sources: list[
        Annotated[LakeBathymetryFile | LakeBathymetryUrl, Field(discriminator="source")]
    ] = Field(min_length=1, description="At least one lake-bathymetry data source.")


def read_bathymetry(spec: Any, request: Request, call: Call) -> Loaded:
    """The bed raster of `spec.path`, read as a user raster."""
    return read_user_raster("lake_bathymetry", spec, call)


lake_bathymetry_file = source("lake_bathymetry", "file", kind="files")(read_bathymetry)


ABACUS_COLUMNS = ("lake_id", "stage", "volume", "sarea")
_LAKE_ID = Field(None, description="Lake id written into the table when the file has no lake_id")


class LakeAbacusFile(_Entry):
    """A stage-volume-area table, CSV or Parquet, with columns stage (m), volume (m3), sarea (m2)."""

    source: Literal["file"] = "file"
    path: Path = Field(
        description="CSV or Parquet table. Relative: project folder, workspace:<name> reads "
        "data/lake_abacus/<name>."
    )
    lake_id: str | None = _LAKE_ID


class LakeAbacusUrl(UrlOptions):
    """A stage-volume-area table at a URL, downloaded once into the data cache."""

    model_config = ConfigDict(extra="forbid")
    source: Literal["url"] = "url"
    lake_id: str | None = _LAKE_ID


class LakeAbacusData(_Section):
    """[data.lake_abacus]: the table sources."""

    refused = {
        "id": (
            "no step read the name of the abacus. Each source names the lake its table "
            "belongs to with lake_id."
        )
    }
    sources: list[Annotated[LakeAbacusFile | LakeAbacusUrl, Field(discriminator="source")]] = Field(
        min_length=1, description="At least one lake-abacus data source."
    )


def _check_abacus(frame, name: str):
    """The abacus law: numeric columns, stage strictly rising, volume not falling.

    The area `sarea` is only kept at 0 or more here. A model that fits the lake bed to it
    also requires it not to fall with stage (`model.lake_bed`).
    """
    import pandas as pd

    missing = [c for c in ABACUS_COLUMNS if c not in frame.columns]
    if missing:
        raise DataError(
            f"abacus contract violated ({name}): missing columns {missing}. Write lake_id, "
            "stage, volume and sarea",
            code="E201",
        )
    frame = frame[list(ABACUS_COLUMNS)].copy()
    frame["lake_id"] = frame["lake_id"].astype(str)
    problems = []
    for col in ("stage", "volume", "sarea"):
        frame[col] = pd.to_numeric(frame[col], errors="coerce").astype(float)
        if frame[col].isna().any():
            problems.append(f"{col} holds a missing or non numeric value")
    if not problems:
        if (frame["volume"] < 0).any() or (frame["sarea"] < 0).any():
            problems.append("volume and sarea must be at least 0")
        for lake, group in frame.groupby("lake_id", sort=False):
            if len(group) < 2:
                problems.append(f"lake {lake} needs at least two rows to bracket the stage range")
            elif not group["stage"].is_monotonic_increasing or group["stage"].duplicated().any():
                problems.append(f"stage must be strictly increasing within lake {lake}")
            elif not group.sort_values("stage")["volume"].is_monotonic_increasing:
                problems.append(f"volume must not decrease with stage within lake {lake}")
    if problems:
        raise DataError(
            f"abacus contract violated ({name}): {'; '.join(problems)}. Fix the table", code="E201"
        )
    return frame


def read_abacus(spec: Any, request: Request, call: Call) -> Loaded:
    """The table of `spec.path` with a lake_id column, checked, as a DataFrame in `features`."""
    import pandas as pd

    path = user_path("lake_abacus", spec, call)
    ext = path.suffix.strip().lower()
    if ext not in (".csv", ".parquet"):
        raise DataError(
            f"unsupported lake-abacus format: '{ext}'. Use a .csv or a .parquet file", code="E201"
        )
    frame = pd.read_parquet(path) if ext == ".parquet" else pd.read_csv(path, comment="#")
    if "lake_id" not in frame.columns:
        frame.insert(0, "lake_id", spec.lake_id if spec.lake_id is not None else path.stem)
    return Loaded(variable="lake_abacus", features=_check_abacus(frame, path.name), files=(path,))


lake_abacus_file = source("lake_abacus", "file", kind="files")(read_abacus)


SERIES = {
    "lake_levels": "lake_level",
    "lake_inflow": "lake_inflow",
    "lake_outflow": "lake_outflow",
    "lake_withdrawal": "lake_withdrawal",
}
"""Each series section and the variable name of its records. Station id is the lake id."""


class LakeSeriesData(_Entry):
    """[data.lake_levels], [data.lake_inflow], [data.lake_outflow], [data.lake_withdrawal]."""

    sources: list[StationFile] = Field(min_length=1, description="At least one source.")


def _series(variable: str, record_variable: str):
    """The `file` source of one lake series, read as chronicles of the lake ids."""

    @source(variable, "file", kind="points")
    def read(spec: StationFile, request: Request, call: Call) -> Loaded:
        """Read the chronicles of the series of one lake variable."""
        return read_chronicles(
            spec,
            request,
            call,
            variable=variable,
            unit=INTERNAL_UNIT[variable],
            record_variable=record_variable,
        )

    return read


def lake_polygons(loaded: Sequence[Loaded], lake_ids: Sequence[str]) -> dict[str, Any]:
    """The footprint of each lake: the union of the rows of its `lake_id`, else the one lake."""
    found: dict[str, Any] = {}
    for item in loaded:
        frame = item.features
        if frame is None or frame.empty:
            continue
        if "lake_id" in frame.columns:
            for lake_id, group in frame.groupby("lake_id"):
                found[str(lake_id)] = group.union_all()
        elif len(lake_ids) == 1:
            found[lake_ids[0]] = frame.union_all()
    return found


def lake_abacus(loaded: Sequence[Loaded]) -> dict[str, dict[str, list[float]]]:
    """The abacus of each lake: its stage, volume and sarea columns as lists."""
    found: dict[str, dict[str, list[float]]] = {}
    for item in loaded:
        if item.features is None:
            continue
        for lake_id, group in item.features.groupby("lake_id"):
            found[str(lake_id)] = {
                c: [float(v) for v in group[c].tolist()] for c in ("stage", "volume", "sarea")
            }
    return found


def lake_bathymetry(loaded: Sequence[Loaded], lake_ids: Sequence[str]) -> dict[str, Raster]:
    """The bed raster of each lake. One raster serves the one lake, else the file name holds the id."""
    rasters = [(item.files[0], item.rasters[0]) for item in loaded if item.rasters]
    if len(rasters) == 1 and len(lake_ids) == 1:
        return {lake_ids[0]: rasters[0][1]}
    return {
        lake_id: raster
        for path, raster in rasters
        for lake_id in lake_ids
        if lake_id in Path(path).stem
    }


SOURCES = {
    "lake_geometry_file": lake_geometry_file,
    "lake_geometry_url": url_source("lake_geometry", read_geometry),
    "lake_bathymetry_file": lake_bathymetry_file,
    "lake_bathymetry_url": url_source("lake_bathymetry", read_bathymetry),
    "lake_abacus_file": lake_abacus_file,
    "lake_abacus_url": url_source("lake_abacus", read_abacus),
    **{f"{v}_file": _series(v, r) for v, r in SERIES.items()},
}
SECTIONS = {
    "lake_geometry": LakeGeometryData,
    "lake_bathymetry": LakeBathymetryData,
    "lake_abacus": LakeAbacusData,
    **dict.fromkeys(SERIES, LakeSeriesData),
}
