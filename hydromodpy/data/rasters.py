"""Soil capacity, substratum, layer base and property maps: the rasters a user brings.

Each one is a file or a url source, read as it is. Soil capacity and substratum take
exactly one raster, layer base one per named base, and a property map one per named map
that a raster flow parameter reads. A raster must declare its CRS. A `default_crs` stands
in only when the entry writes it, the default of the class is never applied.

v2: data/variables/user_rasters.py, data/families/files.py `RasterFileVariable`,
data/common/geometry.py `crs_of_a_user_file`. The v2 converted the file to a cloud
optimised copy. Here the array is read in place, so there is no derived file.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from hydromodpy.call import Call
from hydromodpy.errors import DataError, NotFoundError
from hydromodpy.io import sha256_file
from hydromodpy.terrain.dem import read_raster

from .source import Loaded, Request, UrlOptions, source, url_source

DEFAULT_CRS = "EPSG:2154"
Name = Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_\-]*$")]
_CRS_DOC = (
    "CRS to use for a raster that carries none of its own. Only a value written here is "
    "used: without it, a file with no CRS is refused."
)


class _Entry(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _File(_Entry):
    source: Literal["file"] = "file"
    path: Path = Field(
        description="Raster file (GeoTIFF, ASC). Relative: project folder, workspace:<name> reads data/<variable>/<name>."
    )
    default_crs: str = Field(DEFAULT_CRS, description=_CRS_DOC)


@dataclass(frozen=True)
class RasterLoaded(Loaded):
    """One raster read: `rasters[0]`, its `name` (layer base, property map) and its digest."""

    name: str | None = None
    sha256: str | None = None


def crs_of_a_user_file(crs: object, spec: Any, *, path: Path, variable: str) -> str:
    """The CRS a user file declares, else the `default_crs` the entry wrote, else a refusal."""
    text = "" if crs is None else str(crs).strip()
    if text:
        return text
    if "default_crs" in getattr(spec, "model_fields_set", ()):
        written = str(getattr(spec, "default_crs", "")).strip()
        if written:
            return written
    raise DataError(
        f"{variable}: {path} declares no CRS, and HydroModPy does not guess one. Write the CRS "
        "into the file: for a raster 'gdal_edit.py -a_srs EPSG:<code> <file>', for a vector "
        "'ogr2ogr -a_srs EPSG:<code> <new file> <file>', or a .prj file beside a shapefile",
        code="E201",
    )


def user_path(variable: str, spec: Any, call: Call) -> Path:
    """The file of a source entry, resolved under the data root. It must exist."""
    path = Path(spec.path)
    path = path if path.is_absolute() else call.data_root / path
    if not path.is_file():
        raise NotFoundError(
            f"{variable}: file source path not found: {path}. Check 'path'", code="E211"
        )
    return path.resolve()


def read_user_raster(variable: str, spec: Any, call: Call) -> RasterLoaded:
    """Band 1 of the raster of `spec.path`, with the CRS rule above."""
    path = user_path(variable, spec, call)
    raster = read_raster(path)
    crs = crs_of_a_user_file(raster.crs, spec, path=path, variable=variable)
    return RasterLoaded(
        variable=variable,
        rasters=(replace(raster, crs=crs),),
        files=(path,),
        name=getattr(spec, "name", None),
        sha256=sha256_file(path),
    )


def _reader(variable: str):
    def read(spec: Any, request: Request, call: Call) -> RasterLoaded:
        return read_user_raster(variable, spec, call)

    return source(variable, "file", kind="files")(read), read


# -- soil capacity (mm) and substratum (m) ----------------------------------------------------


class SoilCapacityFile(_File):
    """A raster of soil available water capacity in mm. Read by the soil reservoir only."""


class SoilCapacityUrl(UrlOptions):
    """A remote soil capacity raster, downloaded into the data cache."""

    model_config = ConfigDict(extra="forbid")
    source: Literal["url"] = "url"


class SoilCapacityData(_Entry):
    """[data.soil_capacity]: exactly one raster. It spreads `ru` over classes in a cell."""

    sources: list[Annotated[SoilCapacityFile | SoilCapacityUrl, Field(discriminator="source")]] = (
        Field(min_length=1, max_length=1, description="Exactly one soil capacity raster.")
    )


class SubstratumFile(_File):
    """A raster of the bottom of the aquifer, or of its thickness, by `[domain.depth_model]`."""


class SubstratumUrl(UrlOptions):
    """A remote substratum raster, downloaded into the data cache."""

    model_config = ConfigDict(extra="forbid")
    source: Literal["url"] = "url"
    default_crs: str = Field(DEFAULT_CRS, description=_CRS_DOC)


class SubstratumData(_Entry):
    """[data.substratum]: exactly one bottom surface per model."""

    sources: list[Annotated[SubstratumFile | SubstratumUrl, Field(discriminator="source")]] = Field(
        min_length=1, max_length=1, description="Exactly one substratum data source."
    )


# -- layer base (m) and property map ---------------------------------------------------------


class LayerBaseFile(_File):
    """A raster of the base of one layer, elevations in m in the datum of the DEM."""

    name: Name = Field(description="Name a layer of [[domain.layers.layer]] gives as its surface.")


class LayerBaseUrl(UrlOptions):
    """A remote layer base raster, downloaded into the data cache."""

    model_config = ConfigDict(extra="forbid")
    source: Literal["url"] = "url"
    name: Name = Field(description="Name a layer of [[domain.layers.layer]] gives as its surface.")


def _unique(names: list[str], what: str, section: str) -> None:
    doubles = sorted({n for n in names if names.count(n) > 1})
    if doubles:
        raise ValueError(f"[[data.{section}.sources]] names a {what} twice: {doubles}.")


class LayerBaseData(_Entry):
    """[data.layer_base]: one raster per layer base, each under its own name."""

    sources: list[Annotated[LayerBaseFile | LayerBaseUrl, Field(discriminator="source")]] = Field(
        min_length=1, description="One raster per layer base, each under its own name."
    )

    @field_validator("sources")
    @classmethod
    def _names_are_unique(cls, value: list) -> list:
        _unique([s.name for s in value], "base", "layer_base")
        return value


class PropertyMapFile(_File):
    """A raster of one aquifer property, one value per pixel, in the unit of its parameter."""

    name: Name = Field(description="Name a [flow.param.<id>.field] of kind raster reads it by.")


class PropertyMapData(_Entry):
    """[data.property_map]: one raster per map, each under its own name."""

    sources: list[PropertyMapFile] = Field(
        min_length=1, description="One raster per property map, each under its own name."
    )

    @field_validator("sources")
    @classmethod
    def _names_are_unique(cls, value: list) -> list:
        _unique([s.name for s in value], "map", "property_map")
        return value


soil_capacity_file, _read_soil = _reader("soil_capacity")
substratum_file, _read_substratum = _reader("substratum")
layer_base_file, _read_layer = _reader("layer_base")
property_map_file, _ = _reader("property_map")

SOURCES = {
    "soil_capacity_file": soil_capacity_file,
    "soil_capacity_url": url_source("soil_capacity", _read_soil),
    "substratum_file": substratum_file,
    "substratum_url": url_source("substratum", _read_substratum),
    "layer_base_file": layer_base_file,
    "layer_base_url": url_source("layer_base", _read_layer),
    "property_map_file": property_map_file,
}
SECTIONS = {
    "soil_capacity": SoilCapacityData,
    "substratum": SubstratumData,
    "layer_base": LayerBaseData,
    "property_map": PropertyMapData,
}
