"""The product store of a project: terrain rasters kept between runs.

Each product lives in a folder of `.hmp/products` named by the SHA-256 key of what
it depends on, with its rasters and a manifest (`terrain.json` for the terrain).
A folder whose files do not match the manifest is refused, so a half-written
product is never read back.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import time
import uuid
from collections.abc import Callable
from pathlib import Path

import numpy as np

from hydromodpy.errors import StoreError
from hydromodpy.terrain.dem import Raster
from hydromodpy.terrain.engine import NODATA

# %% constants
TERRAIN_SCHEMA = "hydromodpy.terrain_product.v2"
FILES = {
    "conditioned": "dem_{method}.tif",
    "pointer": "dem_direc.tif",
    "accumulation": "dem_acc.tif",
}


# %% the folder of a product
def store_dir(root: Path) -> Path:
    """Return the folder of the product store of a project.

    Parameters
    ----------
    root : Path
        Root folder of the project. From `Call.root`.

    Returns
    -------
    Path
        Path `.hmp/products` under the root.
    """
    return Path(root) / ".hmp" / "products"


def product_key(kind: str, parts: dict) -> str:
    """SHA-256 of the kind and of a JSON dict of what the product depends on.

    Parameters
    ----------
    kind : str
        Kind of product, such as `terrain`.
    parts : dict
        JSON dict of everything the product depends on. Set in `terrain.delineate._flow`.

    Returns
    -------
    str
        Hexadecimal SHA-256 key.
    """
    text = json.dumps({"kind": kind, **parts}, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode()).hexdigest()


def folder_of(root: Path, key: str) -> Path:
    """Return the folder of the product of a key.

    Parameters
    ----------
    root : Path
        Root folder of the project. From `Call.root`.
    key : str
        Key of the product, from `terrain.products.product_key`.

    Returns
    -------
    Path
        Folder in the store, which may not exist.
    """
    return store_dir(root) / key[:2] / key


def find(root: Path, key: str) -> Path | None:
    """The folder of a product, or None when the store does not hold it.

    Parameters
    ----------
    root : Path
        Root folder of the project. From `Call.root`.
    key : str
        Key of the product, from `terrain.products.product_key`.

    Returns
    -------
    Path | None
        Folder of the product, or None.
    """
    folder = folder_of(root, key)
    return folder if (folder / "meta.json").exists() else None


def put(root: Path, key: str, kind: str, write: Callable[[Path], None]) -> Path:
    """Write a product with `write(folder)` and move it in place. Return its folder.

    Parameters
    ----------
    root : Path
        Root folder of the project. From `Call.root`.
    key : str
        Key of the product, from `terrain.products.product_key`.
    kind : str
        Kind of product, written in its `meta.json`.
    write : Callable[[Path], None]
        Function that writes the files of the product in the folder it receives.

    Returns
    -------
    Path
        Final folder of the product.
    """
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
            tmp.rename(final)
        except OSError:
            if not (final / "meta.json").exists():
                raise
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return final


# %% rasters
def write_raster(path: Path, raster: Raster, nodata: float | None = None) -> None:
    """A lossless GeoTIFF (tiled, deflate) of one band, NaN written as `nodata`.

    Parameters
    ----------
    path : Path
        GeoTIFF file to write. Set in `terrain.products.put_terrain.write`.
    raster : Raster
        Band to write.
    nodata : float | None, optional
        No-data value of the file, that of the raster when None.
    """
    import rasterio
    from rasterio.transform import Affine

    values = raster.values
    fill = raster.nodata if nodata is None else nodata
    if np.issubdtype(values.dtype, np.floating) and fill is not None:
        values = np.where(np.isfinite(values), values, fill).astype(values.dtype)
    rows, cols = values.shape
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
    if rows >= 16 and cols >= 16:
        profile |= {
            "tiled": True,
            "blockxsize": 256 if cols >= 256 else 16,
            "blockysize": 256 if rows >= 256 else 16,
        }
    with rasterio.open(path, "w", **profile) as dst:
        dst.write(values, 1)


def read_raster(path: Path, nan_nodata: bool = False) -> Raster:
    """One band of a GeoTIFF as a Raster; no-data turned to NaN when asked (floats only).

    Parameters
    ----------
    path : Path
        GeoTIFF file. Set in `terrain.products.get_terrain`.
    nan_nodata : bool, optional
        True to read the values as float64 with NaN on no-data.

    Returns
    -------
    Raster
        Band 1 with its transform, CRS and no-data value.
    """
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


# %% the products of the terrain engine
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

    Parameters
    ----------
    root : Path
        Root folder of the project. From `Call.root`.
    key : str
        Key of the product, from `terrain.products.product_key`.
    method : str
        Conditioning method, `provided` for a DEM given conditioned. Set in
        `terrain.delineate._flow`.
    conditioned : Raster
        Conditioned DEM. From `terrain.delineate._flow_of`.
    pointer : Raster
        D8 pointer of the conditioned DEM. From `terrain.delineate._flow_of`.
    accumulation : Raster
        Flow accumulation in cells, in natural logarithm. From `terrain.delineate._flow_of`.
    record : dict[str, str] | None, optional
        Report of the conditioning, None for an empty one. From `terrain.delineate._flow_of`.

    Returns
    -------
    Path
        Folder of the product.
    """

    def write(folder: Path) -> None:
        """Write the three rasters and `terrain.json` in a folder.

        Parameters
        ----------
        folder : Path
            Temporary folder of the product, from `terrain.products.put`.
        """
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

    Parameters
    ----------
    root : Path
        Root folder of the project. From `Call.root`.
    key : str
        Key of the product, from `terrain.products.product_key`.

    Returns
    -------
    tuple[Raster, Raster, Raster] | None
        Conditioned DEM, pointer and accumulation, or None.

    Raises
    ------
    StoreError
        When the files do not match `terrain.json`.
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
    """What the conditioning of a stored terrain product reported.

    Parameters
    ----------
    root : Path
        Root folder of the project. From `Call.root`.
    key : str
        Key of a stored terrain product. From `terrain.products.product_key`.

    Returns
    -------
    dict[str, str]
        Record of the conditioning, empty when there is none.
    """
    folder = find(root, key)
    doc = json.loads((folder / "terrain.json").read_text(encoding="utf-8"))
    return doc.get("record", {})
