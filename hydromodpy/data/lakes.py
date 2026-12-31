"""Lake data: footprint, stage-volume-area table, bed raster, and four observed series.

Geometry, bathymetry and abacus are files or urls read in place. Lake level, inflow,
outflow and withdrawal are folders of chronicles whose station id is the lake id. The
`lake_*` matchers pair what was loaded with the lake ids of the model section; an abacus
travels in `features`.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal

from pydantic import Field

from hydromodpy.call import Call
from hydromodpy.errors import DataError
from hydromodpy.options import Options, user
from hydromodpy.terrain.dem import Raster

from .chronicles import read_chronicles
from .rasters import crs_of_a_user_file, read_user_raster, user_path
from .source import (
    INTERNAL_UNIT,
    CrsOptions,
    DataSection,
    Loaded,
    Request,
    UrlOptions,
    Window,
    source,
    url_source,
)
from .stations import StationFile


# %% lake_geometry: the outlines
class LakeGeometryFile(CrsOptions):
    """A lake footprint (polygons, and the dam line or outlet points) as SHP, GPKG or GeoJSON."""

    source: Literal["file"] = "file"
    path: Path = Field(
        examples=["data:lakes/footprint.gpkg"],
        description="Vector file, relative to the project file, or data:<path>.",
    )


class LakeGeometryUrl(UrlOptions, CrsOptions):
    """A lake footprint at a URL, downloaded once into the data cache."""

    source: Literal["url"] = "url"


class LakeGeometryData(DataSection):
    """[data.lake_geometry]: the outline of each lake and its dam or outlet."""

    variable: ClassVar[str] = "lake_geometry"
    sources: list[Annotated[LakeGeometryFile | LakeGeometryUrl, Field(discriminator="source")]] = (
        Field(
            min_length=1,
            examples=[[{"source": "file", "path": "data:lakes/footprint.gpkg"}]],
            description="Files of the lake outlines, with the dam line or the outlet points.",
        )
    )


def read_geometry(spec: Any, request: Request, call: Call) -> Loaded:
    """The polygons of a vector file, in the CRS of the file.

    Parameters
    ----------
    spec : Any
        Source entry of `[data.lake_geometry]`, a file or a URL already downloaded.
    request : Request
        Variable, cache folder, box, CRS, mask and period asked, from `pipeline.data._request_of`.
    call : Call
        Bounds, lock, data root and stop flag of the run.

    Returns
    -------
    Loaded
        Lake footprints as a GeoDataFrame in `features`.

    Raises
    ------
    DataError
        When the file holds no polygon.
    """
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


# %% lake_bathymetry: the beds
class LakeBathymetryFile(CrsOptions):
    """A lake bed raster (GeoTIFF, ASC), used when a lake enables bed reconstruction."""

    source: Literal["file"] = "file"
    path: Path = Field(
        examples=["data:lakes/bed.tif"],
        description="Raster file, relative to the project file, or data:<path>.",
    )


class LakeBathymetryUrl(UrlOptions, CrsOptions):
    """A lake bed raster at a URL, downloaded once into the data cache."""

    source: Literal["url"] = "url"


class LakeBathymetryData(DataSection):
    """[data.lake_bathymetry]: the bed raster sources."""

    variable: ClassVar[str] = "lake_bathymetry"
    sources: list[
        Annotated[LakeBathymetryFile | LakeBathymetryUrl, Field(discriminator="source")]
    ] = Field(
        min_length=1,
        examples=[[{"source": "file", "path": "data:lakes/bed.tif"}]],
        description="Rasters of the lake beds, one per lake, the lake id in the file name.",
    )


def read_bathymetry(spec: Any, request: Request, call: Call) -> Loaded:
    """The bed raster of `spec.path`, read as a user raster.

    Parameters
    ----------
    spec : Any
        Source entry of `[data.lake_bathymetry]`, a file or a URL already downloaded.
    request : Request
        Variable, cache folder, box, CRS, mask and period asked, from `pipeline.data._request_of`.
    call : Call
        Bounds, lock, data root and stop flag of the run.

    Returns
    -------
    Loaded
        Lake bed raster in `rasters`.
    """
    return read_user_raster("lake_bathymetry", spec, call)


lake_bathymetry_file = source("lake_bathymetry", "file", kind="files")(read_bathymetry)


# %% lake_abacus: stage, volume and area
ABACUS_COLUMNS = ("lake_id", "stage", "volume", "sarea")
_LAKE_ID = user(
    None,
    unset="the file name",
    examples=["cheze"],
    description="Id of the lake of a table that has no lake_id column.",
)


class LakeAbacusFile(Options):
    """A stage-volume-area table, CSV or Parquet, with columns stage (m), volume (m3), sarea (m2)."""

    source: Literal["file"] = "file"
    path: Path = Field(
        examples=["data:lakes/abacus.csv"],
        description="CSV or Parquet table, relative to the project file, or data:<path>.",
    )
    lake_id: str | None = _LAKE_ID


class LakeAbacusUrl(UrlOptions):
    """A stage-volume-area table at a URL, downloaded once into the data cache."""

    source: Literal["url"] = "url"
    lake_id: str | None = _LAKE_ID


class LakeAbacusData(DataSection):
    """[data.lake_abacus]: the volume and area of each lake against its stage."""

    variable: ClassVar[str] = "lake_abacus"
    sources: list[Annotated[LakeAbacusFile | LakeAbacusUrl, Field(discriminator="source")]] = Field(
        min_length=1,
        examples=[[{"source": "file", "path": "data:lakes/abacus.csv"}]],
        description="Tables of the volume and the area of a lake against its stage.",
    )


def _check_abacus(frame, name: str):
    """The abacus law: numeric columns, stage strictly rising, volume not falling.

    Parameters
    ----------
    frame : pd.DataFrame
        Table with the columns lake_id, stage (m), volume (m3) and sarea (m2). Set in
        `data.lakes.read_abacus`.
    name : str
        File name, written in the refusal. From `data.rasters.user_path`.

    Returns
    -------
    pd.DataFrame
        Copy with these four columns, lake_id as text and the others as float.

    Raises
    ------
    DataError
        When a column is missing, a value is not numeric or negative, or the law is not monotonic.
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
    """The table of `spec.path` with a lake_id column, checked, as a DataFrame in `features`.

    Parameters
    ----------
    spec : Any
        Source entry of `[data.lake_abacus]`, a file or a URL already downloaded.
    request : Request
        Variable, cache folder, box, CRS, mask and period asked.
    call : Call
        Bounds, lock, data root and stop flag of the run.

    Returns
    -------
    Loaded
        Checked abacus table in `features`.

    Raises
    ------
    DataError
        When the format is not .csv or .parquet, or the table breaks the abacus contract.
    """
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


# %% lake_level, lake_inflow, lake_outflow, lake_withdrawal: the series
SERIES = ("lake_level", "lake_inflow", "lake_outflow", "lake_withdrawal")
"""Each lake series kind. Station id is the lake id."""


class LakeSeriesData(Window):
    """Base for lake time-series sections."""

    sources: list[StationFile] = Field(
        min_length=1,
        examples=[[{"source": "file", "path": "data:lakes/series"}]],
        description="Files of the series, the station id is the lake id.",
    )


class LakeLevelData(LakeSeriesData):
    """[data.lake_level] the observed water level of each lake."""

    variable: ClassVar[str] = "lake_level"


class LakeInflowData(LakeSeriesData):
    """[data.lake_inflow] the water that enters each lake by a pipe or a river."""

    variable: ClassVar[str] = "lake_inflow"


class LakeOutflowData(LakeSeriesData):
    """[data.lake_outflow] the water that leaves each lake by its outlet."""

    variable: ClassVar[str] = "lake_outflow"


class LakeWithdrawalData(LakeSeriesData):
    """[data.lake_withdrawal] the water pumped out of each lake."""

    variable: ClassVar[str] = "lake_withdrawal"


def _series(variable: str):
    """The `file` source of one lake series, read as chronicles of the lake ids.

    Parameters
    ----------
    variable : str
        Lake series kind, one of `data.lakes.SERIES`.

    Returns
    -------
    Callable
        Source function registered as the `file` source of this variable.
    """

    @source(variable, "file", kind="points")
    def read(spec: StationFile, request: Request, call: Call) -> Loaded:
        """Read the chronicles of the series of one lake variable.

        Parameters
        ----------
        spec : StationFile
            Source entry of the section, a folder of chronicles or one file.
        request : Request
            Variable, cache folder, box, CRS, mask and period asked, from
            `pipeline.data._request_of`.
        call : Call
            Bounds, lock, data root and stop flag of the run.

        Returns
        -------
        Loaded
            Chronicles in the internal unit of the variable, the station id being the lake id.
        """
        return read_chronicles(
            spec,
            request,
            call,
            variable=variable,
            unit=INTERNAL_UNIT[variable],
            record_variable=variable,
        )

    return read


# %% what the model reads of each lake
def lake_polygons(loaded: Sequence[Loaded], lake_ids: Sequence[str]) -> dict[str, Any]:
    """The footprint of each lake: the union of the rows of its `lake_id`, else the one lake.

    Parameters
    ----------
    loaded : Sequence[Loaded]
        Answers of the sources of `[data.lake_geometry]`. From `Given.data` or set in
        `pipeline.mesh.structures_of`.
    lake_ids : Sequence[str]
        Names of the lakes of the model. A file without lake_id column serves only a single one.
        From `ModelOptions.lakes`.

    Returns
    -------
    dict[str, Any]
        Footprint polygon of each lake, by lake id.
    """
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
    """The abacus of each lake: its stage, volume and sarea columns as lists.

    Parameters
    ----------
    loaded : Sequence[Loaded]
        Answers of the sources of `[data.lake_abacus]`. From `Given.data`.

    Returns
    -------
    dict[str, dict[str, list[float]]]
        For each lake id, the lists stage (m), volume (m3) and sarea (m2).
    """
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
    """The bed raster of each lake. One raster serves the one lake, else the file name holds the id.

    Parameters
    ----------
    loaded : Sequence[Loaded]
        Answers of the sources of `[data.lake_bathymetry]`. From `Given.data`.
    lake_ids : Sequence[str]
        Names of the lakes of the model, searched in the file names. From `ModelOptions.lakes`.

    Returns
    -------
    dict[str, Raster]
        Bed raster of each lake, by lake id.
    """
    # The sources of a variable are joined in one answer, with one file per raster.
    rasters = [pair for item in loaded for pair in zip(item.files, item.rasters, strict=True)]
    if len(rasters) == 1 and len(lake_ids) == 1:
        return {lake_ids[0]: rasters[0][1]}
    found: dict[str, Raster] = {}
    for path, raster in rasters:
        named = [lake_id for lake_id in lake_ids if lake_id in Path(path).stem]
        if named:
            # A file named "preretenue" also holds "retenue": the longest id is the lake.
            found[max(named, key=len)] = raster
    return found


# %% registry
SOURCES = {
    "lake_geometry_file": lake_geometry_file,
    "lake_geometry_url": url_source("lake_geometry", read_geometry),
    "lake_bathymetry_file": lake_bathymetry_file,
    "lake_bathymetry_url": url_source("lake_bathymetry", read_bathymetry),
    "lake_abacus_file": lake_abacus_file,
    "lake_abacus_url": url_source("lake_abacus", read_abacus),
    **{f"{v}_file": _series(v) for v in SERIES},
}
SECTIONS = {
    "lake_geometry": LakeGeometryData,
    "lake_bathymetry": LakeBathymetryData,
    "lake_abacus": LakeAbacusData,
    "lake_level": LakeLevelData,
    "lake_inflow": LakeInflowData,
    "lake_outflow": LakeOutflowData,
    "lake_withdrawal": LakeWithdrawalData,
}
