"""Whitebox Workflows, the only module of the tree that imports it.

Every function takes numpy arrays and a transform, writes them to a GeoTIFF in a scratch
folder, runs one Whitebox tool the way HydroModPy 2 ran it, and reads the result back. A
DEM is float64 with NaN on no-data. A D8 pointer is int16 and an accumulation float32,
both with the no-data value Whitebox writes (`NODATA`).

The two depression tools run in a child interpreter. Whitebox 1.3.5 can end the process
that calls them when a worker thread loses a race, so the child dies and is run again.
One worker is used because the parallel result changes from one call to the next.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np

from hydromodpy.errors import TerrainError

NODATA = -32768  # the no-data value of a pointer, an accumulation and a watershed mask
MASK_INSIDE = 1  # value of the cells that drain to the outlet in a watershed mask
MAX_ATTEMPTS = 10  # children run for one depression call, a loaded machine lost the race 3 times
RACE_SIGNATURE = "Error unwrapping 'output'"  # what Whitebox prints when it loses the race

# Whitebox refuses a GeoTIFF with no geokeys. No tool reads the CRS, so one placeholder serves.
PLACEHOLDER_CRS = "EPSG:3857"

Transform = tuple[float, float, float, float, float, float]

# The child imports Whitebox itself, so a panic of the tool ends the child and not the caller.
_CHILD = """
import json, sys
import whitebox_workflows as wbw
tool, source, target, options = sys.argv[1:5]
env = wbw.WbEnvironment()
env.verbose = False
env.max_procs = 1
result = getattr(env, tool)(env.read_raster(source), **json.loads(options))
env.write_raster(result, target, compress=False)
"""


def _write(path: Path, values: np.ndarray, transform: Transform, nodata: float) -> Path:
    import rasterio
    from rasterio.transform import Affine

    profile = {
        "driver": "GTiff",
        "height": values.shape[0],
        "width": values.shape[1],
        "count": 1,
        "dtype": values.dtype.name,
        "crs": PLACEHOLDER_CRS,
        "transform": Affine(*transform),
        "nodata": nodata,
    }
    with rasterio.open(path, "w", **profile) as dst:
        dst.write(values, 1)
    return path


def _read(path: Path) -> np.ndarray:
    import rasterio

    with rasterio.open(path) as src:
        return src.read(1)


def _dem_file(
    dem: np.ndarray, transform: Transform, nodata: float, dtype: str, folder: Path
) -> Path:
    """The DEM as a file, with the no-data value where it is NaN."""
    values = np.where(np.isfinite(dem), dem, nodata).astype(dtype)
    return _write(folder / "dem.tif", values, transform, nodata)


def _dem_back(path: Path, nodata: float) -> np.ndarray:
    values = _read(path).astype(np.float64)
    values[values == nodata] = np.nan
    return values


def _environment():
    import whitebox_workflows as wbw

    env = wbw.WbEnvironment()
    env.verbose = False
    return env


def _depression(tool: str, source: Path, target: Path, options: dict[str, object]) -> None:
    """Run a depression tool on a file in a child interpreter, run again if it lost the race."""
    command = [sys.executable, "-P", "-c", _CHILD, tool, str(source), str(target)]
    command.append(json.dumps(options))
    for attempt in range(1, MAX_ATTEMPTS + 1):
        done = subprocess.run(
            command, capture_output=True, text=True, errors="replace", check=False
        )
        if done.returncode == 0:
            return
        message = done.stderr.strip()
        if RACE_SIGNATURE not in message or attempt == MAX_ATTEMPTS:
            raise TerrainError(
                f"Whitebox {tool} failed in its child process, exit code {done.returncode} "
                f"after {attempt} attempts: {message or 'no message on stderr'}. "
                "Check the DEM and run again",
                code="E1000",
            )


def breach(
    dem: np.ndarray, transform: Transform, nodata: float, work: Path, dtype: str = "float32"
) -> np.ndarray:
    """The DEM with its depressions breached (least cost), NaN on no-data."""
    work.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=work) as scratch:
        folder = Path(scratch)
        source = _dem_file(dem, transform, nodata, dtype, folder)
        _depression("breach_depressions_least_cost", source, folder / "out.tif", {})
        return _dem_back(folder / "out.tif", nodata)


def fill(
    dem: np.ndarray, transform: Transform, nodata: float, work: Path, dtype: str = "float32"
) -> np.ndarray:
    """The DEM with its depressions filled, NaN on no-data.

    Every edge cell is an outlet. A ring of one cell, one metre under the lowest ground, gives
    the priority flood from the edges, and the ring is cut away after the tool. Without it
    Whitebox raised 240 of 1 120 cells of an 8 x 9 km box by up to 35.6 m.
    """
    valid = np.isfinite(dem)
    if not valid.any():
        raise TerrainError("the DEM holds no valid cell. Check the DEM file", code="E1002")
    ground = np.where(valid, dem, nodata).astype(dtype)
    ring = float(ground[valid].min()) - 1.0
    padded = np.pad(ground, 1, constant_values=ring)
    a, b, c, d, e, f = transform
    wide = (a, b, c - a - b, d, e, f - d - e)  # origin moved one cell up and left
    work.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=work) as scratch:
        folder = Path(scratch)
        source = _write(folder / "ring.tif", padded, wide, nodata)
        _depression("fill_depressions", source, folder / "out.tif", {})
        inner = _read(folder / "out.tif")[1:-1, 1:-1].astype(np.float64)
    inner[inner == nodata] = np.nan
    return inner


def d8_pointer(dem: np.ndarray, transform: Transform, nodata: float, work: Path) -> np.ndarray:
    """The D8 pointer of a corrected DEM, Whitebox codes (1 NE, 2 E, 4 SE, 8 S, 16 SW, 32 W, 64 NW, 128 N).

    The DEM goes in as float64 because that is what the breach tool writes. A float32 copy
    moves the sub-millimetre increments of the breach and changes the pointer of 8 000 cells.
    """
    work.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=work) as scratch:
        folder = Path(scratch)
        env = _environment()
        source = _dem_file(dem, transform, nodata, "float64", folder)
        result = env.d8_pointer(env.read_raster(str(source)), esri_pointer=False)
        env.write_raster(result, str(folder / "out.tif"), compress=False)
        return _read(folder / "out.tif")


def accumulation(
    pointer: np.ndarray, transform: Transform, work: Path, *, log: bool = True
) -> np.ndarray:
    """Upstream cell count of each cell from a D8 pointer, natural log if `log`, float32."""
    work.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=work) as scratch:
        folder = Path(scratch)
        env = _environment()
        source = _write(folder / "pointer.tif", pointer, transform, NODATA)
        result = env.d8_flow_accum(
            env.read_raster(str(source)),
            out_type="cells",
            log_transform=log,
            clip=False,
            input_is_pointer=True,
            esri_pntr=False,
        )
        env.write_raster(result, str(folder / "out.tif"), compress=False)
        return _read(folder / "out.tif")


def _point(env, x: float, y: float):
    import whitebox_workflows as wbw

    # A point with no attribute record makes the tools panic, which ends the process.
    field = wbw.AttributeField("FID", wbw.FieldDataType.Int, 6, 0)
    vector = env.new_vector(wbw.VectorGeometryType.Point, [field])
    vector.add_point_record(float(x), float(y))
    vector.add_attribute_record([wbw.FieldData.new_int(1)], False)
    return vector


def snap(
    accum: np.ndarray, transform: Transform, xy: tuple[float, float], distance: float, work: Path
) -> tuple[float, float]:
    """Move a point to the cell of largest accumulation within `distance` (a square window, m)."""
    work.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=work) as scratch:
        folder = Path(scratch)
        env = _environment()
        source = _write(folder / "acc.tif", accum, transform, NODATA)
        snapped = env.snap_pour_points(
            _point(env, *xy), env.read_raster(str(source)), snap_dist=int(distance)
        )
        if snapped.num_records == 0:
            raise TerrainError(
                f"snapping the outlet gave no point within {distance} m. "
                "Move the outlet onto the DEM or raise snap_dist",
                code="E1002",
            )
        point = snapped.records[0].points[0]
        return float(point.x), float(point.y)


def watershed(
    pointer: np.ndarray, transform: Transform, xy: tuple[float, float], work: Path
) -> np.ndarray:
    """Boolean mask of the cells that drain to the outlet at `xy`."""
    work.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=work) as scratch:
        folder = Path(scratch)
        env = _environment()
        source = _write(folder / "pointer.tif", pointer, transform, NODATA)
        result = env.watershed(env.read_raster(str(source)), _point(env, *xy), esri_pntr=False)
        env.write_raster(result, str(folder / "out.tif"), compress=False)
        mask = _read(folder / "out.tif") == MASK_INSIDE
    if not mask.any():
        raise TerrainError(
            f"the outlet at {xy} delineated an empty catchment. "
            "Move the outlet onto a stream or raise snap_dist",
            code="E1004",
        )
    return mask
