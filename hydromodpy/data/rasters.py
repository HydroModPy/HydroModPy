"""The rasters a user brings: soil capacity, substratum, layer base, property maps.

Each one is a file or a url source, read as it is. Soil capacity and substratum take exactly
one raster, layer base one per named base, a property map one per named map. A raster must
declare its CRS; a `default_crs` stands in only when the entry writes it.

The other data sources also find the file of a folder, require a CRS and look up their
cached answer with the functions here.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from hydromodpy.call import Call
from hydromodpy.errors import DataError, NotFoundError
from hydromodpy.io import sha256_file
from hydromodpy.terrain.dem import read_raster

from . import cache
from .lock import key_of, locked_of
from .source import Loaded, Request, UrlOptions, _current_row, source, url_source

DEFAULT_CRS = "EPSG:2154"
Name = Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_\-]*$")]
_CRS_DOC = "CRS of a file that declares none. Only a written value is used."


class _Entry(BaseModel):
    """The base of every user-raster source entry."""

    model_config = ConfigDict(extra="forbid")


class _File(_Entry):
    """A raster file of the user: its path and the CRS used when the file declares none."""

    source: Literal["file"] = "file"
    path: Path = Field(
        description="Raster file (GeoTIFF, ASC). Relative: project folder, workspace:<name> "
        "reads data/<variable>/<name>."
    )
    default_crs: str = Field(DEFAULT_CRS, description=_CRS_DOC)


@dataclass(frozen=True)
class RasterLoaded(Loaded):
    """One raster read: `rasters[0]`, its `name` (layer base, property map) and its digest."""

    name: str | None = None
    sha256: str | None = None


def crs_of_a_user_file(crs: object, spec: Any, *, path: Path, variable: str) -> str:
    """The CRS a user file declares, else the `default_crs` the entry wrote, else a refusal.

    Only a `default_crs` written in the entry is used: the default of the class is never
    applied, so a file with no CRS is refused unless the entry says one.
    """
    text = "" if crs is None else str(crs).strip()
    if not text and "default_crs" in spec.model_fields_set:
        text = str(spec.default_crs).strip()
    return declared_crs(text, path, variable)


def declared_crs(crs: object, path: Path, variable: str) -> str:
    """The CRS a file declares, as a non-empty string, refused when it declares none."""
    text = "" if crs is None else str(crs).strip()
    if not text:
        raise DataError(
            f"{variable}: {path} declares no CRS, and HydroModPy does not guess one. Write it "
            "into the file: 'gdal_edit.py -a_srs EPSG:<code> <file>' for a raster, 'ogr2ogr "
            "-a_srs EPSG:<code> <new file> <file>' for a vector",
            code="E201",
        )
    return text


def first_file(folder: Path, extensions: Sequence[str], variable: str) -> Path:
    """The first file of a folder with one of the extensions, in their order. The EXAMPLE
    scaffolds are never read."""
    for ext in extensions:
        found = [p for p in sorted(folder.glob(f"*{ext}")) if p.stem.upper() != "EXAMPLE"]
        if found:
            return found[0]
    names = ", ".join(e.lstrip(".") for e in extensions)
    raise DataError(
        f"no {variable} file ({names}) found in {folder}. Point 'path' at the file", code="E200"
    )


def cached_row(
    call: Call, variable: str, name: str, bbox: tuple, *, refresh: bool
) -> cache.Row | None:
    """The cache row of `<variable>/<name>` that covers the box and still holds its bytes.

    A file changed since its sidecar was written leaves the cache, and is a refusal in a
    frozen run. `refresh` asks for no row, so the source fetches again.
    """
    if refresh:
        return None
    locked = locked_of(call)
    row = cache.find(cache.scan(call.data_root), variable, name, bbox=bbox, locked=locked)
    return _current_row(row, locked, key_of(variable, name, None))


def user_path(variable: str, spec: Any, call: Call) -> Path:
    """The absolute path of the file of `spec.path`, refused when it is not on disk."""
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
        name=spec.name if "name" in spec.model_fields_set else None,
        sha256=sha256_file(path),
    )


def _reader(variable: str):
    """The `file` source of one raster variable, and the read behind its `url` source."""

    def read(spec: Any, request: Request, call: Call) -> RasterLoaded:
        """Read the raster of `spec.path` as a user raster."""
        return read_user_raster(variable, spec, call)

    return source(variable, "file", kind="files")(read), read


class SoilCapacityFile(_File):
    """A raster of soil available water capacity in mm. Read by the soil reservoir only."""


class SoilCapacityUrl(UrlOptions):
    """A soil capacity raster at a URL, downloaded once into the data cache."""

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
    """A substratum raster at a URL, downloaded once into the data cache."""

    model_config = ConfigDict(extra="forbid")
    source: Literal["url"] = "url"
    default_crs: str = Field(DEFAULT_CRS, description=_CRS_DOC)


class SubstratumData(_Entry):
    """[data.substratum]: exactly one raster of the aquifer bottom or thickness."""

    sources: list[Annotated[SubstratumFile | SubstratumUrl, Field(discriminator="source")]] = Field(
        min_length=1, max_length=1, description="Exactly one substratum data source."
    )


class LayerBaseFile(_File):
    """A raster of the base of one layer, elevations in m in the datum of the DEM."""

    name: Name = Field(description="Name a layer of [[domain.layers.layer]] gives as its surface.")


class LayerBaseUrl(UrlOptions):
    """A layer base raster at a URL, downloaded once into the data cache."""

    model_config = ConfigDict(extra="forbid")
    source: Literal["url"] = "url"
    name: Name = Field(description="Name a layer of [[domain.layers.layer]] gives as its surface.")


def _unique(names: list[str], what: str, section: str) -> None:
    """Refuse when `names` holds a double."""
    doubles = sorted({n for n in names if names.count(n) > 1})
    if doubles:
        raise ValueError(f"[[data.{section}.sources]] names a {what} twice: {doubles}.")


class LayerBaseData(_Entry):
    """[data.layer_base]: one raster per named layer base."""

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
    """[data.property_map]: one raster per named property map."""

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
