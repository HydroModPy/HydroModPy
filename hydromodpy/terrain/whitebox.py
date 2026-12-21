"""Whitebox Workflows, the only module of the tree that imports it.

Every function takes `Raster` objects, writes them to GeoTIFF files in a scratch folder
(`work`), runs one Whitebox tool the way HydroModPy 2 ran it, and reads the result back.
The file keeps the dtype and the no-data value of the `Raster` it comes from, because a
cast between two tools moves the last bits of a number. Only a float raster that holds NaN
is changed on the way in, NaN becoming its no-data value. A function builds its own
`WbEnvironment` and leaves nothing in `work`.

The two depression tools run in a child interpreter. Whitebox 1.3.5 can end the process
that calls them when a worker thread loses a race, so the child dies and is run again.
One worker is used because the parallel result changes from one call to the next.

The file ends with `ENGINE`, the seven members of the terrain port, and `TERRAIN_ENGINES`.
The functions between the engine members and the end are the other tools the terrain files
need, on rasters, shapely polygons and GeoDataFrames.
"""

from __future__ import annotations

import contextlib
import json
import math
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from hydromodpy.errors import TerrainError
from hydromodpy.terrain.dem import Raster
from hydromodpy.terrain.engine import NODATA, Engine

DEM_NODATA = -9999.0  # written for a float raster that holds NaN and declares no no-data
MASK_INSIDE = 1  # value of the cells that drain to the outlet in a watershed mask
MAX_ATTEMPTS = 10  # children run for one depression call, a loaded machine lost the race 3 times
RACE_SIGNATURE = "Error unwrapping 'output'"  # what Whitebox prints when it loses the race
MOVE_THRESHOLD_M = 0.01  # a cell moved by less does not count as lowered or raised

# Whitebox refuses a GeoTIFF with no geokeys. No tool reads the CRS, so one placeholder serves.
PLACEHOLDER_CRS = "EPSG:3857"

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
    """The raster as a GeoTIFF of its own dtype and no-data. NaN becomes the no-data value."""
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
    """What a tool wrote, on the CRS of the raster it ran on. Values are not cast."""
    import rasterio

    with rasterio.open(path) as src:
        return Raster(src.read(1), tuple(src.transform)[:6], like.crs, src.nodata)


def _load(env, raster: Raster, folder: Path, name: str):
    """A Whitebox raster object of `raster`, through a file."""
    return env.read_raster(str(_write(folder / f"{name}.tif", raster)))


def _unload(env, result, folder: Path, like: Raster) -> Raster:
    env.write_raster(result, str(folder / "out.tif"), compress=False)
    return _read(folder / "out.tif", like)


def _dem_back(raster: Raster) -> Raster:
    """A DEM as the conditioning tools return it, float64 with NaN on no-data."""
    values = raster.values.astype(np.float64)
    if raster.nodata is not None:
        values[values == raster.nodata] = np.nan
    return Raster(values, raster.transform, raster.crs, raster.nodata)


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


# -- the seven members of the port ----------------------------------------------------------


def _open_edges(dem: Raster, tool: str, options: dict[str, object], work: Path) -> Raster:
    """Run a depression tool with every edge cell an outlet.

    A ring of one cell, one metre under the lowest ground, gives the priority flood from the
    edges, and the ring is cut away after the tool. Without it Whitebox raised 240 of 1 120
    cells of an 8 x 9 km box by up to 35.6 m. A capped breach ends with a fill, so it needs
    the ring too. A plain breach fills nothing and runs without it.
    """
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
        _depression(tool, _write(folder / "ring.tif", wide), folder / "out.tif", options)
        inner = _read(folder / "out.tif", dem)
    return Raster(inner.values[1:-1, 1:-1], dem.transform, dem.crs, inner.nodata)


def breach_length_cells(max_distance: float, cell: float) -> int:
    """The breach length in whole cells, rounded up and never below one.

    The ratio is rounded first so that 200 m on a 25 m grid is 8 cells and not 9.
    """
    return max(1, math.ceil(round(max_distance / cell, 9)))


def condition(
    dem: Raster,
    method: str,
    work: Path,
    max_depth: float | None = None,
    max_distance: float | None = None,
) -> Raster:
    """The DEM with its depressions removed, float64 with NaN on no-data.

    `dem` holds NaN on no-data. The dtype of `dem.values` is the dtype of the file given to
    Whitebox, so hand it the dtype of the DEM file. `capped_breach` needs `max_depth` (m,
    the cost cap of a breach path) and `max_distance` (m, the longest breach).
    """
    if method == "fill":
        done = _open_edges(dem, "fill_depressions", {}, work)
    elif method == "breach":
        with _scratch(work) as folder:
            _depression(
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


@dataclass(frozen=True)
class CappedBreachReport:
    """What a capped breach did, measured from the DEM before and after."""

    cells_lowered: int
    cells_raised: int
    max_lowering_m: float
    max_raise_m: float
    max_dist_cells: int
    max_cost_m: float
    move_threshold_m: float


def capped_breach_report(
    before: Raster, after: Raster, max_depth: float, max_distance: float
) -> CappedBreachReport:
    """Measure a capped breach. `max_depth` and `max_distance` are the ones given to `condition`.

    The caller warns when `max_lowering_m` is above `max_cost_m` plus `move_threshold_m`,
    because the cap bounds the cost of one breach path and not the depth of one cell.
    """
    a = before.values.astype(np.float64)
    b = after.values.astype(np.float64)
    valid = np.isfinite(a) & np.isfinite(b)
    if before.nodata is not None:
        valid &= a != before.nodata
    if after.nodata is not None:
        valid &= b != after.nodata
    diff = np.where(valid, b - a, 0.0)
    cell = max(abs(before.transform[0]), abs(before.transform[4]))
    return CappedBreachReport(
        cells_lowered=int(np.count_nonzero(diff < -MOVE_THRESHOLD_M)),
        cells_raised=int(np.count_nonzero(diff > MOVE_THRESHOLD_M)),
        max_lowering_m=float(max(0.0, -diff.min())) if diff.size else 0.0,
        max_raise_m=float(max(0.0, diff.max())) if diff.size else 0.0,
        max_dist_cells=breach_length_cells(max_distance, cell),
        max_cost_m=float(max_depth),
        move_threshold_m=MOVE_THRESHOLD_M,
    )


def d8_pointer(dem: Raster, work: Path) -> Raster:
    """The D8 pointer of a conditioned DEM, int16, Whitebox codes (1 NE, 2 E, 4 SE ... 128 N).

    The DEM goes in as float64 because that is what the breach tool writes. A float32 copy
    moves the sub-millimetre increments of the breach and changes the pointer of 8 000 cells.
    """
    env = _environment()
    with _scratch(work) as folder:
        result = env.d8_pointer(_load(env, dem, folder, "dem"), esri_pointer=False)
        return _unload(env, result, folder, dem)


def accumulation(pointer: Raster, work: Path, units: str = "cells", log: bool = True) -> Raster:
    """Upstream count (`units` "cells") or area (`units` "m2") of each cell, float32."""
    if units not in ("cells", "m2"):
        raise TerrainError(
            f"accumulation units {units!r} are not cells or m2. Pick one", code="E1001"
        )
    env = _environment()
    with _scratch(work) as folder:
        result = env.d8_flow_accum(
            _load(env, pointer, folder, "pointer"),
            out_type="cells" if units == "cells" else "catchment area",
            log_transform=log,
            clip=False,
            input_is_pointer=True,
            esri_pntr=False,
        )
        return _unload(env, result, folder, pointer)


def streams(accumulation_cells: Raster, threshold: float, work: Path) -> Raster:
    """1 on the cells whose accumulation is above `threshold`, no-data elsewhere.

    The accumulation is a count, not a log. Whitebox leaves no-data and not 0 on the other
    cells here, as the v2 port did. `extract_streams` gives the 0 background.
    """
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
    """Move the outlet inside a window of `distance` m, then the mask of the cells that drain to it.

    Without `streams` the outlet goes to the largest `accumulation_raster` of the window, and
    the window side is `int(distance)` as the v2 passed it. With `streams` it goes to the
    nearest stream cell (Jenson snap). The mask is True where the cells drain to the outlet.
    """
    env = _environment()
    with _scratch(work) as folder:
        if streams is None:
            snapped = env.snap_pour_points(
                _point(env, *outlet),
                _load(env, accumulation_raster, folder, "acc"),
                snap_dist=int(distance),
            )
        else:
            snapped = env.jenson_snap_pour_points(
                _point(env, *outlet),
                _load(env, streams, folder, "streams"),
                snap_dist=float(distance),
            )
        if snapped.num_records == 0:
            raise TerrainError(
                f"snapping the outlet gave no point within {distance} m. "
                "Move the outlet onto the DEM or raise snap_dist",
                code="E1002",
            )
        point = snapped.records[0].points[0]
        xy = (float(point.x), float(point.y))
        # The tool leaves an outlet where it was when its window holds no stream cell.
        if streams is not None and not _on_stream(streams, *xy):
            raise TerrainError(
                f"no cell of the stream network lies in a snap window of {distance} m "
                f"around {outlet}. Raise snap_dist or lower the stream threshold",
                code="E1002",
            )
        shed = env.watershed(_load(env, pointer, folder, "pointer"), snapped, esri_pntr=False)
        mask = _unload(env, shed, folder, pointer).values == MASK_INSIDE
    if not mask.any():
        raise TerrainError(
            f"the outlet at {outlet} delineated an empty catchment. "
            "Move the outlet onto a stream or raise snap_dist",
            code="E1004",
        )
    return xy, mask


def mass_flux(
    dem: Raster, loading: Raster, efficiency: Raster, absorption: Raster, work: Path
) -> Raster:
    """The D8 mass flux of `loading` along the flow paths of `dem`."""
    env = _environment()
    with _scratch(work) as folder:
        result = env.d8_mass_flux(
            _load(env, dem, folder, "dem"),
            _load(env, loading, folder, "loading"),
            _load(env, efficiency, folder, "efficiency"),
            _load(env, absorption, folder, "absorption"),
        )
        return _unload(env, result, folder, dem)


def trace_downstream(pointer: Raster, seeds: Raster, work: Path) -> Raster:
    """The D8 flow paths that leave each seed cell, down to the edge.

    A seed is a cell whose value is not 0 and not no-data, as Whitebox reads a point raster.
    """
    env = _environment()
    with _scratch(work) as folder:
        points = env.raster_to_vector_points(_load(env, seeds, folder, "seeds"))
        result = env.trace_downslope_flowpaths(points, _load(env, pointer, folder, "pointer"))
        return _unload(env, result, folder, pointer)


# -- the other tools the terrain files need -------------------------------------------------


def accumulation_of_dem(dem: Raster, work: Path) -> Raster:
    """Upstream cell count of each cell, drawn from the DEM itself and not from a pointer."""
    env = _environment()
    with _scratch(work) as folder:
        result = env.d8_flow_accum(
            _load(env, dem, folder, "dem"),
            out_type="cells",
            log_transform=False,
            clip=False,
            input_is_pointer=False,
            esri_pntr=False,
        )
        return _unload(env, result, folder, dem)


def extract_streams(
    accumulation_cells: Raster, threshold: float, zero_background: bool, work: Path
) -> Raster:
    """1 on the cells above `threshold`, 0 (`zero_background`) or no-data elsewhere."""
    env = _environment()
    with _scratch(work) as folder:
        result = env.extract_streams(
            _load(env, accumulation_cells, folder, "acc"),
            threshold=float(threshold),
            zero_background=zero_background,
        )
        return _unload(env, result, folder, accumulation_cells)


def remove_short_streams(
    pointer: Raster, stream_raster: Raster, min_length: float, work: Path
) -> Raster:
    """The streams without the head streams shorter than `min_length` (map units)."""
    env = _environment()
    with _scratch(work) as folder:
        result = env.remove_short_streams(
            _load(env, pointer, folder, "pointer"),
            _load(env, stream_raster, folder, "streams"),
            min_length=float(min_length),
        )
        return _unload(env, result, folder, stream_raster)


def strahler_order(pointer: Raster, stream_raster: Raster, work: Path) -> Raster:
    """The Strahler order of each stream cell, 0 elsewhere."""
    env = _environment()
    with _scratch(work) as folder:
        result = env.strahler_stream_order(
            _load(env, pointer, folder, "pointer"),
            _load(env, stream_raster, folder, "streams"),
            zero_background=True,
        )
        return _unload(env, result, folder, stream_raster)


def stream_links(pointer: Raster, stream_raster: Raster, work: Path) -> Raster:
    """The link identifier of each stream cell, 0 elsewhere."""
    env = _environment()
    with _scratch(work) as folder:
        result = env.stream_link_identifier(
            _load(env, pointer, folder, "pointer"),
            _load(env, stream_raster, folder, "streams"),
            zero_background=True,
        )
        return _unload(env, result, folder, stream_raster)


def _vector(env, geometry, crs, folder: Path, name: str):
    """A Whitebox vector of a GeoDataFrame or of one shapely geometry, through a shapefile."""
    import geopandas as gpd

    frame = (
        geometry
        if isinstance(geometry, gpd.GeoDataFrame)
        else gpd.GeoDataFrame(geometry=[geometry], crs=crs)
    )
    path = folder / f"{name}.shp"
    frame.to_file(path)
    return env.read_vector(str(path))


def _lines(vector, crs):
    """The lines of a Whitebox vector as a GeoDataFrame of LineString or MultiLineString."""
    import geopandas as gpd
    from shapely.geometry import LineString, MultiLineString

    lines = []
    for record in vector.records:
        points = list(record.points)
        if len(points) < 2:
            continue
        starts = sorted({int(p) for p in record.parts if 0 <= int(p) < len(points)})
        if not starts:
            starts = [0]
        if starts[0] != 0:
            starts = [0, *starts]
        starts.append(len(points))
        parts = []
        for begin, end in zip(starts[:-1], starts[1:], strict=True):
            if end - begin >= 2:
                parts.append(LineString([(float(p.x), float(p.y)) for p in points[begin:end]]))
        if parts:
            lines.append(parts[0] if len(parts) == 1 else MultiLineString(parts))
    frame = gpd.GeoDataFrame(geometry=lines, crs=crs)
    if not frame.empty:
        frame = frame[~frame.geometry.is_empty & ~frame.geometry.isna()].copy()
    return frame


def streams_to_lines(
    stream_raster: Raster, pointer: Raster, all_vertices: bool, work: Path, clip=None
):
    """The stream cells as lines, a GeoDataFrame in the CRS of `pointer`.

    With `clip`, a shapely polygon, the lines are cut by it inside Whitebox before they are
    read, which is the order of the v2 and not the same as `clip_lines` on the result.
    """
    env = _environment()
    with _scratch(work) as folder:
        vector = env.raster_streams_to_vector(
            _load(env, stream_raster, folder, "streams"),
            _load(env, pointer, folder, "pointer"),
            all_vertices=bool(all_vertices),
        )
        if clip is not None:
            vector = env.clip(vector, _vector(env, clip, pointer.crs, folder, "clip"))
        return _lines(vector, pointer.crs)


def clip_lines(lines, polygon, work: Path):
    """The lines of a GeoDataFrame cut by a shapely polygon (the CRS of the frame is kept)."""
    env = _environment()
    with _scratch(work) as folder:
        vector = env.clip(
            _vector(env, lines, lines.crs, folder, "lines"),
            _vector(env, polygon, lines.crs, folder, "clip"),
        )
        return _lines(vector, lines.crs)


def clip_raster(raster: Raster, polygon, maintain_dimensions: bool, work: Path) -> Raster:
    """The raster cut by a shapely polygon, to its box or (`maintain_dimensions`) on its grid."""
    env = _environment()
    with _scratch(work) as folder:
        result = env.clip_raster_to_polygon(
            _load(env, raster, folder, "raster"),
            _vector(env, polygon, raster.crs, folder, "polygon"),
            maintain_dimensions=maintain_dimensions,
        )
        return _unload(env, result, folder, raster)


def polygon_to_lines(polygon, crs, work: Path):
    """The outline of a shapely polygon as lines, a GeoDataFrame in `crs`."""
    env = _environment()
    with _scratch(work) as folder:
        return _lines(env.polygons_to_lines(_vector(env, polygon, crs, folder, "polygon")), crs)


def rasterize(features, field: str | None, base: Raster, work: Path) -> Raster:
    """Burn lines, polygons or points of a GeoDataFrame on the grid of `base`, no-data -32768.

    `field` is a numeric column whose value goes in the cells, or None for the feature number.
    The kind of the first geometry decides the tool, as in the v2.
    """
    kind = features.geometry.type.iloc[0] if not features.empty else "LineString"
    if kind in ("Polygon", "MultiPolygon"):
        tool = "vector_polygons_to_raster"
    elif kind in ("LineString", "MultiLineString", "Line"):
        tool = "vector_lines_to_raster"
    elif kind in ("Point", "MultiPoint"):
        tool = "vector_points_to_raster"
    else:
        raise TerrainError(
            f"cannot rasterize a {kind} geometry. Give lines, polygons or points", code="E1003"
        )
    env = _environment()
    with _scratch(work) as folder:
        options = {"base_raster": _load(env, base, folder, "base")}
        if field is not None:
            options["field_name"] = field
        burned = getattr(env, tool)(
            _vector(env, features, features.crs, folder, "features"), **options
        )
        result = env.set_nodata_value(burned, back_value=NODATA)
        return _unload(env, result, folder, base)


def raster_to_points(raster: Raster, work: Path):
    """One point per cell that is not 0 and not no-data, a GeoDataFrame with FID and VALUE."""
    import geopandas as gpd

    env = _environment()
    with _scratch(work) as folder:
        points = env.raster_to_vector_points(_load(env, raster, folder, "raster"))
        if points.num_records == 0:
            return gpd.GeoDataFrame(geometry=[], crs=raster.crs)
        env.write_vector(points, str(folder / "points.shp"))
        return gpd.read_file(folder / "points.shp").set_crs(raster.crs, allow_override=True)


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
