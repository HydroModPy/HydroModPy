"""The Whitebox Workflows terrain engine, the only module of the tree that imports it.

Whitebox (Lindsay) provides the seven members of the engine port on rasters: the
depression tools (fill_depressions, breach_depressions_least_cost after Lindsay
2016), the D8 pointer (O'Callaghan and Mark 1984), the flow accumulation, the
stream extraction, the watershed of a snapped outlet, the mass flux and the
downslope traces. Rasters cross the process boundary as GeoTIFF files. The
depression tools run in a child interpreter because the library calls
process::exit on a panic, which would end the caller.
"""

from __future__ import annotations

import contextlib
import json
import math
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

import numpy as np

from hydromodpy.errors import TerrainError
from hydromodpy.events import detail
from hydromodpy.terrain.dem import DEM_NODATA, Raster
from hydromodpy.terrain.engine import Engine

MASK_INSIDE = 1  # value of the cells that drain to the outlet in a watershed mask
MAX_ATTEMPTS = 10  # a loaded machine lost the Whitebox race more than once
RACE_SIGNATURE = "Error unwrapping 'output'"  # what Whitebox prints when it loses the race
PLACEHOLDER_CRS = "EPSG:3857"  # Whitebox refuses a GeoTIFF with no geokeys; no tool reads the CRS

# The child imports Whitebox itself, so a panic of the tool ends the child, not the caller.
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


# -- files and environment ------------------------------------------------------------------


@contextlib.contextmanager
def _scratch(work: Path) -> Iterator[Path]:
    work.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=work) as folder:
        yield Path(folder)


def _environment():
    import whitebox_workflows as wbw

    env = wbw.WbEnvironment()
    env.verbose = False
    return env


def _write(path: Path, raster: Raster) -> Path:
    """The raster as a GeoTIFF of its own dtype and no-data; NaN becomes no-data."""
    import rasterio
    from rasterio.transform import Affine

    values, nodata = raster.values, raster.nodata
    if values.dtype.kind == "f" and np.isnan(values).any():
        nodata = DEM_NODATA if nodata is None else nodata
        values = np.where(np.isnan(values), nodata, values).astype(values.dtype)
    profile = {
        "driver": "GTiff",
        "height": values.shape[0],
        "width": values.shape[1],
        "count": 1,
        "dtype": values.dtype.name,
        "crs": PLACEHOLDER_CRS,
        "transform": Affine(*raster.transform),
        "nodata": nodata,
    }
    with rasterio.open(path, "w", **profile) as dst:
        dst.write(values, 1)
    return path


def _read(path: Path, like: Raster) -> Raster:
    """What a tool wrote, on the CRS of its input; values are not cast."""
    import rasterio

    with rasterio.open(path) as src:
        return Raster(src.read(1), tuple(src.transform)[:6], like.crs, src.nodata)


def _load(env, raster: Raster, folder: Path, name: str):
    return env.read_raster(str(_write(folder / f"{name}.tif", raster)))


def _unload(env, result, folder: Path, like: Raster) -> Raster:
    env.write_raster(result, str(folder / "out.tif"), compress=False)
    return _read(folder / "out.tif", like)


def _run(tool: str, like: Raster, work: Path, *inputs: Raster, **options) -> Raster:
    """Run one Whitebox tool on `inputs` through files in `work`, read the result back."""
    env = _environment()
    with _scratch(work) as folder:
        loaded = [_load(env, r, folder, f"in{i}") for i, r in enumerate(inputs)]
        return _unload(env, getattr(env, tool)(*loaded, **options), folder, like)


def _dem_back(raster: Raster) -> Raster:
    """A DEM as the conditioning tools return it: float64, NaN on no-data."""
    values = raster.values.astype(np.float64)
    if raster.nodata is not None:
        values[values == raster.nodata] = np.nan
    return Raster(values, raster.transform, raster.crs, raster.nodata)


def _in_child(tool: str, source: Path, target: Path, options: dict[str, object]) -> None:
    """Run a tool in a child interpreter, again if it lost the race. What it prints goes to the log."""
    command = [sys.executable, "-P", "-c", _CHILD, tool, str(source), str(target)]
    command.append(json.dumps(options))
    for attempt in range(1, MAX_ATTEMPTS + 1):
        done = subprocess.run(
            command, capture_output=True, text=True, errors="replace", check=False
        )
        if done.returncode == 0:
            if words := " ".join(done.stdout.replace("*", "").split()):
                detail(f"Whitebox {tool}: {words}")
            return
        message = done.stderr.strip()
        if RACE_SIGNATURE not in message or attempt == MAX_ATTEMPTS:
            raise TerrainError(
                f"Whitebox {tool} failed in its child process, exit code {done.returncode} "
                f"after {attempt} attempts: {message or 'no message on stderr'}. Check the DEM",
                code="E1000",
            )


# -- the seven members of the port ----------------------------------------------------------


def _open_edges(dem: Raster, tool: str, options: dict[str, object], work: Path) -> Raster:
    """Run a depression tool on the DEM padded with a one-cell ring one metre below its
    lowest cell, then cut the ring away: the ring drains the border out, so only the
    interior depressions are filled or breached."""
    values = dem.values
    valid = np.isfinite(values)
    if dem.nodata is not None:
        valid &= values != dem.nodata
    if not valid.any():
        raise TerrainError("the DEM holds no valid cell. Check the DEM file", code="E1002")
    nodata = DEM_NODATA if dem.nodata is None else dem.nodata
    ground = np.where(valid, values, nodata).astype(values.dtype)
    ring = float(ground[valid].min()) - 1.0
    padded = np.pad(ground, 1, constant_values=ring)
    a, b, c, d, e, f = dem.transform
    wide = Raster(padded, (a, b, c - a - b, d, e, f - d - e), dem.crs, nodata)
    with _scratch(work) as folder:
        _in_child(tool, _write(folder / "ring.tif", wide), folder / "out.tif", options)
        inner = _read(folder / "out.tif", dem)
    return Raster(inner.values[1:-1, 1:-1], dem.transform, dem.crs, inner.nodata)


def breach_length_cells(max_distance: float, cell: float) -> int:
    """The breach length in whole cells: `max_distance` m never breached shorter, so the
    count of cells is rounded up and never below one."""
    return max(1, math.ceil(round(max_distance / cell, 9)))


def condition(
    dem: Raster,
    method: str,
    work: Path,
    max_depth: float | None = None,
    max_distance: float | None = None,
) -> Raster:
    """The DEM with its depressions removed, float64 with NaN on no-data: `fill` raises
    each closed depression to its spill level (fill_depressions), `breach` carves through
    its barrier (breach_depressions_least_cost, Lindsay 2016), `capped_breach` the same
    within max_depth of lowering and max_distance of path length."""
    if method == "fill":
        done = _open_edges(dem, "fill_depressions", {}, work)
    elif method == "breach":
        with _scratch(work) as folder:
            _in_child(
                "breach_depressions_least_cost",
                _write(folder / "dem.tif", dem),
                folder / "out.tif",
                {},
            )
            done = _read(folder / "out.tif", dem)
    elif method == "capped_breach":
        if max_depth is None or max_distance is None:
            raise TerrainError(
                "capped_breach needs max_depth and max_distance. Give both", code="E1003"
            )
        cell = max(abs(dem.transform[0]), abs(dem.transform[4]))
        options = {
            "max_dist": breach_length_cells(max_distance, cell),
            "max_cost": float(max_depth),
            "fill_deps": True,
        }
        done = _open_edges(dem, "breach_depressions_least_cost", options, work)
    else:
        raise TerrainError(
            f"conditioning method {method!r} is not fill, breach or capped_breach. Pick one",
            code="E1001",
        )
    return _dem_back(done)


def d8_pointer(dem: Raster, work: Path) -> Raster:
    """The D8 pointer of a conditioned DEM (d8_pointer, O'Callaghan and Mark 1984):
    int16, each cell coded to its steepest-descent neighbour (1 NE ... 128 N), 0 on a
    cell with none, in the Whitebox code convention (esri_pointer=False)."""
    return _run("d8_pointer", dem, work, dem, esri_pointer=False)


def accumulation(pointer: Raster, work: Path, units: str = "cells", log: bool = True) -> Raster:
    """The upstream count of each cell, itself included (d8_flow_accum on a pointer):
    in cells, or in m2 when `units` is "m2", float32, logarithm when `log`."""
    if units not in ("cells", "m2"):
        raise TerrainError(
            f"accumulation units {units!r} are not cells or m2. Pick one", code="E1001"
        )
    options = {
        "out_type": "cells" if units == "cells" else "catchment area",
        "log_transform": log,
        "clip": False,
        "input_is_pointer": True,
        "esri_pntr": False,
    }
    # in a child: on a pointer, the tool prints on the standard output of its process
    with _scratch(work) as folder:
        source = _write(folder / "pointer.tif", pointer)
        _in_child("d8_flow_accum", source, folder / "out.tif", options)
        return _read(folder / "out.tif", pointer)


def streams(accumulation_cells: Raster, threshold: float, work: Path) -> Raster:
    """The stream raster (extract_streams): 1 on the cells whose accumulation is above
    `threshold`, no-data elsewhere."""
    return extract_streams(accumulation_cells, threshold, False, work)


def _point(env, x: float, y: float):
    import whitebox_workflows as wbw

    # A point with no attribute record makes the tools panic, which ends the process.
    field = wbw.AttributeField("FID", wbw.FieldDataType.Int, 6, 0)
    vector = env.new_vector(wbw.VectorGeometryType.Point, [field])
    vector.add_point_record(float(x), float(y))
    vector.add_attribute_record([wbw.FieldData.new_int(1)], False)
    return vector


def _on_stream(raster: Raster, x: float, y: float) -> bool:
    """True when the cell that holds (x, y) has a positive value that is not no-data."""
    a, _, c, _, e, f = raster.transform
    col, row = math.floor((x - c) / a), math.floor((y - f) / e)
    rows, cols = raster.values.shape
    if not (0 <= row < rows and 0 <= col < cols):
        return False
    value = raster.values[row, col]
    return bool(raster.nodata is None or value != raster.nodata) and bool(value > 0.0)


def delineate(
    pointer: Raster,
    accumulation_raster: Raster,
    outlet: tuple[float, float],
    distance: float,
    work: Path,
    streams: Raster | None = None,
) -> tuple[tuple[float, float], np.ndarray]:
    """Snap the outlet inside a window of `distance` m (snap_pour_points on the
    accumulation, jenson_snap_pour_points on the streams), then the mask of the cells
    that drain to the snapped point (watershed). Returns the snapped (x, y) and the mask.
    """
    env = _environment()
    with _scratch(work) as folder:
        point = _point(env, *outlet)
        if streams is None:
            snapped = env.snap_pour_points(
                point, _load(env, accumulation_raster, folder, "acc"), snap_dist=int(distance)
            )
        else:
            snapped = env.jenson_snap_pour_points(
                point, _load(env, streams, folder, "streams"), snap_dist=float(distance)
            )
        if snapped.num_records == 0:
            raise TerrainError(
                f"snapping the outlet gave no point within {distance} m. Move the outlet or raise site.snap_window",
                code="E1002",
            )
        xy = (float(snapped.records[0].points[0].x), float(snapped.records[0].points[0].y))
        if streams is not None and not _on_stream(streams, *xy):
            raise TerrainError(
                f"no stream cell lies in a snap window of {distance} m around {outlet}. "
                "Raise site.snap_window or lower the threshold of site.streams",
                code="E1002",
            )
        shed = env.watershed(_load(env, pointer, folder, "pointer"), snapped, esri_pntr=False)
        mask = _unload(env, shed, folder, pointer).values == MASK_INSIDE
    if not mask.any():
        raise TerrainError(
            f"the outlet at {outlet} delineated an empty catchment. Move the outlet or raise site.snap_window",
            code="E1004",
        )
    return xy, mask


def mass_flux(
    dem: Raster, loading: Raster, efficiency: Raster, absorption: Raster, work: Path
) -> Raster:
    """The D8 mass flux of `loading` along the flow paths of `dem` (d8_mass_flux): each
    cell passes on what `efficiency` lets through, minus what `absorption` retains."""
    return _run("d8_mass_flux", dem, work, dem, loading, efficiency, absorption)


def trace_downstream(pointer: Raster, seeds: Raster, work: Path) -> Raster:
    """The D8 flow paths that leave each seed cell, down to the edge of the domain
    (trace_downslope_flowpaths on the raster points of `seeds`)."""
    env = _environment()
    with _scratch(work) as folder:
        points = env.raster_to_vector_points(_load(env, seeds, folder, "seeds"))
        traced = env.trace_downslope_flowpaths(points, _load(env, pointer, folder, "pointer"))
        return _unload(env, traced, folder, pointer)


def accumulation_of_dem(dem: Raster, work: Path) -> Raster:
    """Upstream cell count of each cell (d8_flow_accum on the DEM itself, not on a
    pointer), float32, no log."""
    return _run(
        "d8_flow_accum",
        dem,
        work,
        dem,
        out_type="cells",
        log_transform=False,
        clip=False,
        input_is_pointer=False,
        esri_pntr=False,
    )


def extract_streams(
    accumulation_cells: Raster, threshold: float, zero_background: bool, work: Path
) -> Raster:
    """The stream raster (extract_streams): 1 on the cells above `threshold`, 0 when
    `zero_background`, no-data elsewhere."""
    return _run(
        "extract_streams",
        accumulation_cells,
        work,
        accumulation_cells,
        threshold=float(threshold),
        zero_background=zero_background,
    )


def remove_short_streams(
    pointer: Raster, stream_raster: Raster, min_length: float, work: Path
) -> Raster:
    """The streams without the headwater streams shorter than `min_length` in map units
    (remove_short_streams)."""
    return _run(
        "remove_short_streams",
        stream_raster,
        work,
        pointer,
        stream_raster,
        min_length=float(min_length),
    )


def strahler_order(pointer: Raster, stream_raster: Raster, work: Path) -> Raster:
    """The Strahler order of each stream cell, 0 elsewhere (strahler_stream_order)."""
    return _run(
        "strahler_stream_order", stream_raster, work, pointer, stream_raster, zero_background=True
    )


def stream_links(pointer: Raster, stream_raster: Raster, work: Path) -> Raster:
    """The link identifier of each stream cell, 0 elsewhere (stream_link_identifier)."""
    return _run(
        "stream_link_identifier", stream_raster, work, pointer, stream_raster, zero_background=True
    )


def streams_to_lines(
    stream_raster: Raster, pointer: Raster, all_vertices: bool, work: Path, clip=None
):
    """The stream cells as lines in the CRS of `pointer` (raster_streams_to_vector),
    cut by the polygon `clip` when given."""
    import geopandas as gpd

    from hydromodpy.terrain import vectors

    env = _environment()
    with _scratch(work) as folder:
        vector = env.raster_streams_to_vector(
            _load(env, stream_raster, folder, "streams"),
            _load(env, pointer, folder, "pointer"),
            all_vertices=bool(all_vertices),
        )
        env.write_vector(vector, str(folder / "lines.shp"))
        lines = gpd.read_file(folder / "lines.shp").set_crs(pointer.crs, allow_override=True)
    return vectors.clip_lines(lines, clip) if clip is not None else lines


ENGINE = Engine(
    condition=condition,
    d8_pointer=d8_pointer,
    accumulation=accumulation,
    streams=streams,
    delineate=delineate,
    mass_flux=mass_flux,
    trace_downstream=trace_downstream,
)

TERRAIN_ENGINES = {"whitebox_workflows": ENGINE}
