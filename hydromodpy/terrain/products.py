"""The product store of a project: terrain rasters and meshes kept between runs.

A product is a folder `<root>/.hmp/products/<key[:2]>/<key>/` with its files and a
`meta.json` (`key`, `kind`, `bytes`, `written_at`). The key is the SHA-256 of what the
product depends on (inputs, method, engine), so a second run with the same DEM and the
same options reads the rasters back instead of running the engine again. A product is
written in a hidden folder, then moved in place by one rename: a reader never sees half
of it, and two runs that build it at the same time keep the first.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import time
import uuid
from collections.abc import Callable
from pathlib import Path

import numpy as np

from hydromodpy.errors import StoreError
from hydromodpy.terrain.dem import Raster

TERRAIN_SCHEMA = "hydromodpy.terrain_product.v1"
FILES = {
    "conditioned": "dem_{method}.tif",
    "pointer": "dem_direc.tif",
    "accumulation": "dem_acc.tif",
}
"""File names of the three terrain rasters, as the v2 names them."""
NODATA = -32768.0


def store_dir(root: Path) -> Path:
    return Path(root) / ".hmp" / "products"


def product_key(kind: str, parts: dict) -> str:
    """SHA-256 of the kind and of a JSON dict of what the product depends on."""
    text = json.dumps({"kind": kind, **parts}, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode()).hexdigest()


def folder_of(root: Path, key: str) -> Path:
    return store_dir(root) / key[:2] / key


def find(root: Path, key: str) -> Path | None:
    """The folder of a product, or None when the store does not hold it."""
    folder = folder_of(root, key)
    return folder if (folder / "meta.json").exists() else None


def put(root: Path, key: str, kind: str, write: Callable[[Path], None]) -> Path:
    """Write a product with `write(folder)` and move it in place. Return its folder."""
    final = folder_of(root, key)
    if (final / "meta.json").exists():
        return final
    tmp = store_dir(root) / ".tmp" / f"{key}.{uuid.uuid4().hex}"
    tmp.mkdir(parents=True)
    try:
        write(tmp)
        size = sum(f.stat().st_size for f in tmp.iterdir() if f.is_file())
        meta = {"key": key, "kind": kind, "bytes": size, "written_at": time.time()}
        (tmp / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
        final.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.rename(tmp, final)
        except OSError:
            if not (final / "meta.json").exists():
                raise
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return final


def write_raster(path: Path, raster: Raster, nodata: float | None = None) -> None:
    """A lossless GeoTIFF (tiled, deflate) of one band, NaN written as `nodata`."""
    import rasterio
    from rasterio.transform import Affine

    values = raster.values
    fill = raster.nodata if nodata is None else nodata
    if np.issubdtype(values.dtype, np.floating) and fill is not None:
        values = np.where(np.isfinite(values), values, fill).astype(values.dtype)
    rows, cols = values.shape
    tiled = rows >= 16 and cols >= 16
    profile = {
        "driver": "GTiff",
        "height": rows,
        "width": cols,
        "count": 1,
        "dtype": values.dtype.name,
        "crs": raster.crs,
        "transform": Affine(*raster.transform),
        "nodata": fill,
        "compress": "deflate",
    }
    if tiled:
        profile |= {
            "tiled": True,
            "blockxsize": 256 if cols >= 256 else 16,
            "blockysize": 256 if rows >= 256 else 16,
        }
    with rasterio.open(path, "w", **profile) as dst:
        dst.write(values, 1)


def read_raster(path: Path, nan_nodata: bool = False) -> Raster:
    """One band of a GeoTIFF as a Raster; no-data turned to NaN when asked (floats only)."""
    import rasterio

    with rasterio.open(path) as src:
        values = src.read(1)
        nodata = src.nodata
        crs = src.crs.to_string() if src.crs else None
        transform = tuple(src.transform)[:6]
    if nan_nodata and nodata is not None:
        values = values.astype(np.float64)
        values[values == nodata] = np.nan
    return Raster(values, transform, crs, nodata)


def put_terrain(
    root: Path,
    key: str,
    method: str,
    conditioned: Raster,
    pointer: Raster,
    accumulation: Raster,
    record: dict[str, str] | None = None,
) -> Path:
    """Store the three rasters of the terrain engine with their `terrain.json`.

    The conditioned DEM keeps the no-data value of its source, as the v2 product did.
    `record` is what the conditioning reported (the capped breach limits it reached).
    """

    def write(folder: Path) -> None:
        names = {k: v.format(method=method) for k, v in FILES.items()}
        write_raster(folder / names["conditioned"], conditioned)
        write_raster(folder / names["pointer"], pointer, NODATA)
        write_raster(folder / names["accumulation"], accumulation, NODATA)
        doc = {
            "schema": TERRAIN_SCHEMA,
            "method": method,
            "conditioned_name": names["conditioned"],
            "pointer_convention": "d8_wbt",
            "accumulation": {"units": "cells", "transform": "ln"},
            "nodata": NODATA,
            "crs": conditioned.crs,
            "conditioned_dtype": conditioned.values.dtype.name,
            "record": record or {},
            "files": {
                k: {"name": n, "bytes": (folder / n).stat().st_size} for k, n in names.items()
            },
        }
        (folder / "terrain.json").write_text(json.dumps(doc), encoding="utf-8")

    return put(root, key, "terrain", write)


def get_terrain(root: Path, key: str) -> tuple[Raster, Raster, Raster] | None:
    """(conditioned DEM with NaN on no-data, pointer, accumulation), or None on a miss.

    The rasters come back with the dtypes a fresh run gives. A product whose schema or file
    sizes differ from its `terrain.json` is refused, since a run must not read it.
    """
    folder = find(root, key)
    if folder is None:
        return None
    doc = json.loads((folder / "terrain.json").read_text(encoding="utf-8"))
    broken = doc.get("schema") != TERRAIN_SCHEMA or any(
        not (folder / f["name"]).is_file() or (folder / f["name"]).stat().st_size != f["bytes"]
        for f in doc["files"].values()
    )
    if broken:
        raise StoreError(
            f"the terrain product {folder} does not match its terrain.json, delete the folder "
            "and run again",
            code="E800",
        )
    conditioned = read_raster(folder / doc["conditioned_name"], nan_nodata=True)
    values = conditioned.values.astype(doc["conditioned_dtype"])
    conditioned = Raster(values, conditioned.transform, conditioned.crs, conditioned.nodata)
    pointer = read_raster(folder / FILES["pointer"])
    accumulation = read_raster(folder / FILES["accumulation"])
    return conditioned, pointer, accumulation


def get_record(root: Path, key: str) -> dict[str, str]:
    """What the conditioning of a stored terrain product reported."""
    folder = find(root, key)
    doc = json.loads((folder / "terrain.json").read_text(encoding="utf-8"))
    return doc.get("record", {})
