"""The rasters a user brings: the soil capacity and the named maps of `[data.maps]`.

Each raster is read as it is, masked by `nodata` when declared, and converted to SI when
`unit` is declared. A raster must declare its CRS unless `crs` is written in the entry.

The other data sources also find the file of a folder, require a CRS and look up their
cached answer with the functions here.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal

import numpy as np
from pydantic import Field, model_validator

from hydromodpy.call import Call
from hydromodpy.errors import DataError, NotFoundError
from hydromodpy.io import sha256_file
from hydromodpy.options import expert, user
from hydromodpy.terrain.dem import read_raster
from hydromodpy.units import to_si

from . import cache, http
from .lock import key_of, locked_of
from .source import (
    CrsOptions,
    DataSection,
    Loaded,
    Request,
    UrlOptions,
    _current_row,
    source,
    url_source,
)

Name = Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_\-]*$")]


class _RasterFile(CrsOptions):
    """A raster file of the user: its path and optional CRS override."""

    source: Literal["file"] = "file"
    path: Path = Field(
        examples=["data:soil/capacity.tif"],
        description="Raster file (GeoTIFF, ASC), relative to the project file, or data:<path>.",
    )


@dataclass(frozen=True)
class RasterLoaded(Loaded):
    """One raster read, `rasters[0]`, and its digest."""

    sha256: str | None = None


def crs_of_a_user_file(crs: object, spec: Any, *, path: Path, variable: str) -> str:
    """The CRS a user file declares, else the `crs` written in the entry, else a refusal."""
    text = "" if crs is None else str(crs).strip()
    fallback = getattr(spec, "crs", None)
    if not text and fallback:
        text = str(fallback).strip()
    return declared_crs(text, path, variable)


def declared_crs(crs: object, path: Path, variable: str) -> str:
    """The CRS a file declares, as a non-empty string, refused when it declares none."""
    text = "" if crs is None else str(crs).strip()
    if not text:
        raise DataError(
            f"{variable}: {path} declares no CRS, and HydroModPy does not guess one. Write it "
            "into the file or set crs on the source",
            code="E201",
        )
    return text


def first_file(folder: Path, extensions: Sequence[str], variable: str) -> Path:
    """The first file of a folder with one of the extensions, in their order. EXAMPLE scaffolds
    are never read."""
    for ext in extensions:
        found = [p for p in sorted(folder.glob(f"*{ext}")) if p.stem.upper() != "EXAMPLE"]
        if found:
            return found[0]
    names = ", ".join(e.lstrip(".") for e in extensions)
    raise DataError(
        f"no {variable} file ({names}) found in {folder}. Point 'path' at the file", code="E200"
    )


def cached_row(
    call: Call,
    variable: str,
    name: str,
    bbox: tuple,
    *,
    refresh: bool,
    product_version: str | None = None,
) -> cache.Row | None:
    """The cache row of `<variable>/<name>` that covers the box and still holds its bytes."""
    if refresh:
        return None
    locked = locked_of(call)
    row = cache.find(
        cache.scan(call.data_root),
        variable,
        name,
        bbox=bbox,
        product_version=product_version,
        locked=locked,
    )
    return _current_row(row, locked, key_of(variable, name, None))


def user_path(variable: str, spec: Any, call: Call) -> Path:
    """The absolute path of the file of `spec.path`, refused when it is not on disk."""
    path = Path(spec.path)
    path = path if path.is_absolute() else call.root / path
    if not path.is_file():
        raise NotFoundError(
            f"{variable}: file source path not found: {path}. Check 'path'", code="E211"
        )
    return path.resolve()


def read_user_raster(variable: str, spec: Any, call: Call) -> RasterLoaded:
    """Band 1 of the raster of `spec.path`, masked by `nodata` and converted to SI when `unit` is set."""
    path = user_path(variable, spec, call)
    raster = read_raster(path)
    crs = crs_of_a_user_file(raster.crs, spec, path=path, variable=variable)
    values, nodata = raster.values, raster.nodata
    written = getattr(spec, "nodata", None)
    nodata = nodata if written is None else float(written)
    unit = getattr(spec, "unit", None)
    if unit is not None or written is not None:
        # a code such as -9999 is turned into nan before the values are converted
        values = values.astype(float)
        if nodata is not None:
            values = np.where(values == nodata, np.nan, values)
        nodata = float("nan")
    if unit is not None:
        values = np.asarray(to_si(values, unit), dtype=float)
    return RasterLoaded(
        variable=variable,
        rasters=(replace(raster, values=values, crs=crs, nodata=nodata),),
        files=(path,),
        sha256=sha256_file(path),
    )


def _reader(variable: str):
    """The `file` source of one raster variable, and the read behind its `url` source."""

    def read(spec: Any, request: Request, call: Call) -> RasterLoaded:
        """Read the raster of `spec.path` as a user raster."""
        return read_user_raster(variable, spec, call)

    return source(variable, "file", kind="files")(read), read


class SoilCapacityFile(_RasterFile):
    """A raster of soil available water capacity in mm. Read by the soil reservoir only."""


class SoilCapacityUrl(UrlOptions, CrsOptions):
    """A soil capacity raster at a URL, downloaded once into the data cache."""

    source: Literal["url"] = "url"


class SoilCapacityData(DataSection):
    """[data.soil_capacity]: exactly one raster. It spreads soil capacity over classes in a cell."""

    variable: ClassVar[str] = "soil_capacity"
    sources: list[Annotated[SoilCapacityFile | SoilCapacityUrl, Field(discriminator="source")]] = (
        Field(
            min_length=1,
            max_length=1,
            examples=[[{"source": "file", "path": "data:soil/capacity.tif"}]],
            description="The one raster of the soil available water capacity.",
        )
    )


class MapEntry(CrsOptions):
    """[data.maps.<name>] a raster read by [model] by its name: a local file or a URL."""

    choices = ({"path": (), "url": ("sha256", "license")},)

    path: Path | None = user(
        None,
        unset="the url is read",
        examples=["data:maps/k.tif"],
        description="Raster file (GeoTIFF, ASC), relative to the project file, or data:<path>.",
    )
    url: str | None = user(
        None,
        unset="the path is read",
        examples=["https://example.org/k.tif"],
        description="Remote address of the raster, downloaded once into the data cache.",
    )
    sha256: str | None = expert(
        None,
        pattern=r"^[0-9a-fA-F]{64}$",
        unset="not checked",
        examples=["9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"],
        description="SHA-256 digest of the file, 64 hex digits. A download that differs is refused.",
    )
    license: str | None = expert(
        None,
        unset="undetermined",
        examples=["CC-BY-4.0"],
        description="Licence of a downloaded file, written beside it in the data cache.",
    )
    unit: str | None = user(
        None,
        unset="the values are taken as they are",
        examples=["m/day"],
        description="Unit of the raster values, converted to SI when the map is loaded.",
    )
    nodata: float | None = user(
        None,
        unset="the code written in the file",
        examples=[-9999.0],
        description="Value that marks a missing cell when the file declares none.",
    )

    @classmethod
    def expand(cls, value: Any) -> Any:
        """Accept a bare path, a bare URL, or a table (an explicit matching `source` is stripped)."""
        if isinstance(value, Path):
            return {"path": value}
        if isinstance(value, str):
            return {"url": value} if "://" in value else {"path": value}
        if isinstance(value, dict) and "source" in value:
            tag = value["source"]
            if tag not in ("file", "url"):
                raise ValueError(
                    f"[data.maps] unknown source {tag!r}; write path or url (file or url)"
                )
            rest = {k: v for k, v in value.items() if k != "source"}
            if tag == "file" and "url" in rest and "path" not in rest:
                raise ValueError("source = 'file' needs path, not url")
            if tag == "url" and "path" in rest and "url" not in rest:
                raise ValueError("source = 'url' needs url, not path")
            return rest
        return value

    @model_validator(mode="after")
    def _complete(self) -> MapEntry:
        """A map has a path or a url, a url is https or pinned, and unit is a known unit."""
        if self.path is None and self.url is None:
            raise ValueError("write path or url for a map")
        if self.url is not None:
            try:
                http.guard_url(
                    Call.local("."), self.url, pinned=bool(self.sha256), resolve_dns=False
                )
            except Exception as error:
                raise ValueError(getattr(error, "message", str(error))) from error
        if self.unit is not None:
            to_si(1.0, self.unit)
        return self

    @property
    def source(self) -> Literal["file", "url"]:
        """The source kind of this map entry: `'url'` when `url` is set, else `'file'`."""
        return "url" if self.url is not None else "file"


soil_capacity_file, _read_soil = _reader("soil_capacity")
map_file, _read_map = _reader("maps")

SOURCES = {
    "soil_capacity_file": soil_capacity_file,
    "soil_capacity_url": url_source("soil_capacity", _read_soil),
    "maps_file": map_file,
    "maps_url": url_source("maps", _read_map),
}
SECTIONS = {"soil_capacity": SoilCapacityData}
