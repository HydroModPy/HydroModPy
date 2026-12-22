"""Find, in a projected DEM, the outlets whose catchment reaches a wanted size, and the polygons.

The scan follows the order of the reasoning: condition the DEM (fill or breach),
point every cell downhill (D8, O'Callaghan and Mark 1984), accumulate the cells
upstream of each one, pick candidate outlets on the border of the domain or as the
tile maxima of the accumulation with a minimum spacing, delineate every candidate at
once on the receiver graph, keep the catchments above `min_area`, and optionally
keep only the headwaters (Strahler order at most `max_strahler`, area near a target,
little overlap between the polygons).

Areas are km2 at the call (`min_area`, `target_km2`) and m2 in the returned table,
whose columns are the ones a sites table of `hydromodpy.campaign` reads: `site`,
`x_outlet`, `y_outlet`, `area` in m2 and the polygon, plus `strahler`. Write the table
with `catchments.to_file("watersheds.gpkg", layer="catchments")`.

The four calls below replace the four presets of the former scan workflow (s3 100 km2,
s3 10 km2, headwater 100 km2, 1000 km2), all on the Whitebox engine breached:

    find_catchments(dem, 2.0, outlets="tiles", tile_km=10.0, per_tile=5, spacing_km=4.0,
        max_outlets=50, headwater=True, max_strahler=3, target_km2=100.0, tolerance=1.0,
        work=work, engine="whitebox_workflows", conditioning="breach")
    find_catchments(dem, 2.0, outlets="tiles", tile_km=38.0, per_tile=1, spacing_km=6.0,
        max_outlets=50, headwater=True, max_strahler=3, target_km2=10.0, tolerance=1.0,
        work=work, engine="whitebox_workflows", conditioning="breach")
    find_catchments(dem, 2.0, outlets="tiles", tile_km=25.0, per_tile=1, spacing_km=6.0,
        max_outlets=50, headwater=True, max_strahler=4, target_km2=100.0, tolerance=0.5,
        work=work, engine="whitebox_workflows", conditioning="breach")
    find_catchments(dem, 200.0, outlets="tiles", tile_km=38.0, per_tile=1, spacing_km=20.0,
        max_outlets=50, headwater=True, max_strahler=6, target_km2=1000.0, tolerance=0.5,
        min_ratio=0.7, work=work, engine="whitebox_workflows", conditioning="breach")

The routing is the terrain port of `hydromodpy.terrain`; this module only picks the
outlets and cuts the polygons. References: O'Callaghan and Mark 1984 (D8), Strahler
1957 (stream order), Wang and Liu 2006 (fill), Lindsay 2016 (breach).
"""

from __future__ import annotations

import warnings
from math import ceil, log2
from pathlib import Path
from typing import Any

import numpy as np

from hydromodpy.errors import ConfigError, TerrainError
from hydromodpy.terrain import TERRAIN_ENGINES, vectors
from hydromodpy.terrain.delineate import check_dem, outline_of, valid_cells
from hydromodpy.terrain.dem import Raster, read_raster
from hydromodpy.terrain.streams import d8_receivers

M2_PER_KM2 = 1_000_000.0
"""Square metres of one square kilometre, the area unit of the call."""

KM_PER_M = 1_000.0
"""Metres of one kilometre, the length unit of the tile and spacing arguments."""


def _as_raster(dem: Raster | str | Path) -> Raster:
    """A DEM given as a `Raster` or as the path of a raster file."""
    if isinstance(dem, Raster):
        return dem
    return read_raster(Path(dem).expanduser())


def _region_polygon(region: Any, crs: str | None) -> Any:
    """The study region as one shapely polygon in the CRS of the DEM: a geometry, or
    the union of the features of a vector file reprojected to `crs`."""
    import geopandas as gpd
    from shapely import Geometry

    if isinstance(region, Geometry):
        return region
    frame = gpd.read_file(Path(region).expanduser())
    if frame.empty:
        raise ConfigError(f"the region file {region} holds no feature", code="E101")
    if frame.crs is None:
        raise ConfigError(f"the region file {region} declares no CRS", code="E101")
    return frame.to_crs(crs).union_all()


def _border_mask(valid: np.ndarray) -> np.ndarray:
    """The valid cells with at least one invalid neighbour, the rim of the domain."""
    padded = np.pad(valid, 1, constant_values=False)
    surrounded = np.ones(valid.shape, dtype=bool)
    for drow in (-1, 0, 1):
        for dcol in (-1, 0, 1):
            if drow or dcol:
                surrounded &= padded[
                    1 + drow : 1 + drow + valid.shape[0], 1 + dcol : 1 + dcol + valid.shape[1]
                ]
    return valid & ~surrounded


def _border_outlets(candidates: np.ndarray, accumulation: np.ndarray) -> list[tuple[int, int]]:
    """One outlet per 8-connected component of the candidate rim: its cell of largest
    accumulation, so two rim cells of one component give one outlet."""
    from scipy import ndimage

    labels, count = ndimage.label(candidates, structure=np.ones((3, 3), dtype=int))
    if count == 0:
        return []
    rows, cols = np.nonzero(candidates)
    lab = labels[rows, cols]
    order = np.lexsort((rows, cols, -accumulation[rows, cols], lab))
    seen = np.zeros(count + 1, dtype=bool)
    outlets: list[tuple[int, int]] = []
    for position in order:
        if seen[lab[position]]:
            continue
        seen[lab[position]] = True
        outlets.append((int(rows[position]), int(cols[position])))
    return outlets


def _tile_outlets(
    candidates: np.ndarray,
    accumulation: np.ndarray,
    dx: float,
    dy: float,
    *,
    tile_km: float,
    per_tile: int,
    spacing_km: float,
    max_outlets: int,
    target_cells: float | None,
) -> list[tuple[int, int]]:
    """The candidate outlets of a tile scan: per tile the `per_tile` cells of largest
    accumulation (the nearest to `target_cells` first when given), at least
    `spacing_km` from every outlet already taken, at most `max_outlets` in all."""
    rows, cols = candidates.shape
    tile_rows = max(1, int(round(tile_km * KM_PER_M / dy)))
    tile_cols = max(1, int(round(tile_km * KM_PER_M / dx)))
    spacing2 = (spacing_km * KM_PER_M) ** 2
    taken: list[tuple[int, int]] = []
    for row0 in range(0, rows, tile_rows):
        for col0 in range(0, cols, tile_cols):
            if len(taken) >= max_outlets:
                return taken
            sub = candidates[row0 : row0 + tile_rows, col0 : col0 + tile_cols]
            rr, cc = np.nonzero(sub)
            if rr.size == 0:
                continue
            vals = accumulation[row0 + rr, col0 + cc]
            if target_cells is None:
                order = np.argsort(-vals, kind="stable")
            else:
                order = np.lexsort((-vals, np.abs(vals - target_cells)))
            picked = 0
            for position in order:
                row, col = int(row0 + rr[position]), int(col0 + cc[position])
                if spacing2 > 0.0 and any(
                    ((col - c) * dx) ** 2 + ((row - r) * dy) ** 2 < spacing2 for r, c in taken
                ):
                    continue
                taken.append((row, col))
                picked += 1
                if picked >= per_tile or len(taken) >= max_outlets:
                    break
    return taken


def _snap_cells(
    accumulation: np.ndarray, cells: list[tuple[int, int]], snap_m: float, dx: float, dy: float
) -> list[tuple[int, int]]:
    """Each outlet moved to the cell of largest accumulation in the square window of
    `snap_m` around it, half-width `floor(snap_m / (2 * cell))` cells per axis, the
    snap of `snap_pour_points`. `snap_m` of 0 keeps the cells."""
    if snap_m <= 0.0:
        return cells
    rows, cols = accumulation.shape
    half_rows, half_cols = int(snap_m // (2.0 * dy)), int(snap_m // (2.0 * dx))
    snapped: list[tuple[int, int]] = []
    for row, col in cells:
        r0, r1 = max(0, row - half_rows), min(rows, row + half_rows + 1)
        c0, c1 = max(0, col - half_cols), min(cols, col + half_cols + 1)
        window = accumulation[r0:r1, c0:c1]
        best = np.unravel_index(int(np.nanargmax(window)), window.shape)
        snapped.append((r0 + int(best[0]), c0 + int(best[1])))
    return snapped


def _watershed_labels(receiver: np.ndarray, seeds: dict[int, int]) -> np.ndarray:
    """For every cell, the id of the first seed cell reached downstream along the
    receiver graph (-1 when there is none), by pointer doubling: the jump of a cell is
    its receiver, a seed or a root jumps to itself so no jump passes over a seed, and
    each round the label follows the jump then the jump doubles, so `ceil(log2(n))`
    rounds cover the longest path of the grid."""
    size = receiver.size
    labels = np.full(size, -1, dtype=np.int64)
    for cell, outlet_id in seeds.items():
        labels[cell] = outlet_id
    is_seed = labels >= 0
    jump = np.where(receiver >= 0, receiver, np.arange(size))
    jump[is_seed] = np.flatnonzero(is_seed)
    for _ in range(ceil(log2(max(size, 2))) + 1):
        labels = np.where(is_seed, labels, labels[jump])
        jump = jump[jump]
    return labels


def _upstream_of(outlet_id: int, downstream: dict[int, int]) -> list[int]:
    """The outlet and those above it, `downstream` giving the outlet each one drains to."""
    found = [outlet_id]
    for one in found:  # grows while it is read, up the tree of outlets
        found += [above for above, below in downstream.items() if below == one]
    return found


def _strahler_orders(
    receiver: np.ndarray, stream: np.ndarray, accumulation: np.ndarray
) -> np.ndarray:
    """The Strahler order of each stream cell (Strahler 1957), 0 off the streams.
    The accumulation increases strictly downstream, so the stream cells sorted by
    ascending accumulation are processed donors first."""
    flat_stream = stream.ravel()
    cells = np.flatnonzero(flat_stream)
    order = np.zeros(receiver.size, dtype=np.int64)
    if cells.size == 0:
        return order
    donors: dict[int, list[int]] = {}
    for cell in cells.tolist():
        up = int(receiver[cell])
        if up >= 0 and flat_stream[up]:
            donors.setdefault(up, []).append(cell)
    cells = cells[np.argsort(accumulation.ravel()[cells], kind="stable")]
    for cell in cells.tolist():
        upstream = donors.get(cell, ())
        if not upstream:
            order[cell] = 1
            continue
        highest = max(int(order[up]) for up in upstream)
        order[cell] = (
            highest + 1 if sum(int(order[up]) == highest for up in upstream) > 1 else highest
        )
    return order


def _headwater_choice(
    rows: list[dict[str, Any]],
    target_m2: float,
    *,
    tolerance: float,
    min_ratio: float,
    max_overlap: float,
) -> list[dict[str, Any]]:
    """The headwater basins: area in the window around the target, no other outlet of
    the window inside the polygon, then a greedy pass in order of closeness to the
    target that refuses an overlap above `max_overlap` of the smaller basin."""
    from shapely.geometry import Point

    lower = target_m2 * max(0.0, 1.0 - tolerance, min_ratio)
    upper = target_m2 * (1.0 + tolerance)
    window = [row for row in rows if lower <= row["area"] <= upper]
    heads = [
        row
        for row in window
        if not any(
            other is not row and row["geometry"].covers(Point(other["x_outlet"], other["y_outlet"]))
            for other in window
        )
    ]
    if heads:
        window = heads
    window = sorted(window, key=lambda row: (abs(row["area"] - target_m2), -row["area"]))
    kept: list[dict[str, Any]] = []
    for row in window:
        geometry = row["geometry"]
        if any(
            geometry.intersects(other["geometry"])
            and geometry.intersection(other["geometry"]).area
            > max_overlap * min(geometry.area, other["geometry"].area)
            for other in kept
        ):
            continue
        kept.append(row)
    return kept


def find_catchments(
    dem: Raster | str | Path,
    min_area: float,
    *,
    region: Any = None,
    work: Path | str,
    engine: str = "whitebox_workflows",
    conditioning: str = "breach",
    outlets: str = "border",
    tile_km: float = 25.0,
    per_tile: int = 1,
    spacing_km: float = 8.0,
    max_outlets: int = 200,
    snap: float = 0.0,
    headwater: bool = False,
    max_strahler: int = 1,
    target_km2: float | None = None,
    tolerance: float = 0.30,
    min_ratio: float = 0.50,
    max_overlap: float = 0.05,
) -> Any:
    """The catchments of at least `min_area` km2 of a projected DEM, one row each.

    `dem` is a `Raster` or a raster file path, in a projected CRS in metres; `region`
    clips it first (a polygon in the CRS of the DEM, or a vector file path). The
    routing is the terrain `engine` with `conditioning` on the scratch folder `work`.
    Candidate outlets are the border (`outlets="border"`) or the tile maxima
    (`outlets="tiles"`), snapped to the largest accumulation of a window of `snap` m
    when `snap` is above 0. With `headwater=True` only the catchments of Strahler
    order at most `max_strahler`, of area within `tolerance` (and at least
    `min_ratio`) around `target_km2` (`min_area` when unset), overlapping by at most
    `max_overlap`, are kept. A catchment with cells without altitude is left out, with a
    warning. One cut by the edge of the DEM or of the region is given as it is cut.

    A catchment is every cell that drains through its outlet. An outlet below another one holds the
    catchment of the upper one, so two rows are disjoint or nested.

    The returned GeoDataFrame holds one row per catchment in the CRS of the DEM:
    `site` (catchment_001, ...), `area` (m2), `x_outlet`/`y_outlet` (m), `strahler`, the
    polygon `geometry`, sorted by decreasing area: the columns a sites table of
    `hydromodpy.campaign` reads.
    """
    import geopandas as gpd
    from shapely.geometry import box

    dem = _as_raster(dem)
    check_dem(dem, dem.dx, None)
    if engine not in TERRAIN_ENGINES:
        raise ConfigError(
            f"terrain engine {engine!r} is not one of {', '.join(TERRAIN_ENGINES)}", code="E101"
        )
    if region is not None:
        polygon = _region_polygon(region, dem.crs)
        if not polygon.intersects(box(*dem.bounds)):
            raise ConfigError("the region does not touch the DEM", code="E101")
        dem = vectors.clip_raster(dem, polygon, False)
    measured = valid_cells(dem).ravel()
    if outlets not in ("border", "tiles"):
        raise ConfigError(f"outlets is 'border' or 'tiles', not {outlets!r}", code="E101")
    if min_area <= 0.0:
        raise ConfigError(f"min_area is {min_area} km2, use a value above 0", code="E101")
    work = Path(work)
    work.mkdir(parents=True, exist_ok=True)

    port = TERRAIN_ENGINES[engine]
    conditioned = port.condition(dem, conditioning, work)
    pointer = port.d8_pointer(conditioned, work)
    accumulation = port.accumulation(pointer, work, units="cells", log=False)

    valid = valid_cells(accumulation)
    values = np.where(valid, accumulation.values.astype(np.float64), np.nan)
    a, _, _, _, e, _ = dem.transform
    dx, dy = abs(float(a)), abs(float(e))
    cell_area_m2 = dx * dy
    threshold_cells = min_area * M2_PER_KM2 / cell_area_m2
    reachable = values[valid]
    largest_km2 = float(np.nanmax(reachable)) * cell_area_m2 / M2_PER_KM2 if reachable.size else 0.0
    if largest_km2 < min_area:
        raise TerrainError(
            f"no cell of the DEM drains {min_area:g} km2, the largest accumulation is "
            f"{largest_km2:.3f} km2. Lower min_area",
            code="E1002",
        )
    stream = valid & (values >= threshold_cells)

    target_km2 = min_area if target_km2 is None else float(target_km2)
    target_cells = target_km2 * M2_PER_KM2 / cell_area_m2
    candidates = stream
    if headwater:
        # only a cell whose accumulation is already near the target can give a basin
        # of the target size
        lower = target_cells * max(0.0, 1.0 - tolerance, min_ratio)
        upper = target_cells * (1.0 + tolerance)
        candidates = stream & (values >= lower) & (values <= upper)
        if not candidates.any():
            raise TerrainError(
                f"no stream cell drains between {lower * cell_area_m2 / M2_PER_KM2:.3f} "
                f"and {upper * cell_area_m2 / M2_PER_KM2:.3f} km2 around the target "
                f"{target_km2:g} km2. Widen tolerance or lower min_ratio",
                code="E1002",
            )

    if outlets == "border":
        cells = _border_outlets(candidates & _border_mask(valid), values)
    else:
        cells = _tile_outlets(
            candidates,
            values,
            dx,
            dy,
            tile_km=tile_km,
            per_tile=per_tile,
            spacing_km=spacing_km,
            max_outlets=max_outlets,
            target_cells=target_cells if headwater else None,
        )
    cells = _snap_cells(values, cells, snap, dx, dy)
    cells = [cell for cell in cells if values[cell] >= threshold_cells]
    if not cells:
        raise TerrainError(
            "no outlet candidate left above the accumulation threshold. Lower min_area "
            "or raise snap",
            code="E1002",
        )

    receiver = d8_receivers(pointer.values)
    seeds = {row * values.shape[1] + col: index + 1 for index, (row, col) in enumerate(cells)}
    labels = _watershed_labels(receiver, seeds)
    orders = _strahler_orders(receiver, stream, values)

    rows: list[dict[str, Any]] = []
    holed = 0
    # two candidates snapped to one cell keep one id, the other one labels nothing
    downstream = {
        one: int(labels[receiver[seed]]) if receiver[seed] >= 0 else -1
        for seed, one in seeds.items()
    }
    for outlet_id, (row, col) in enumerate(cells, start=1):
        inside = np.isin(labels, _upstream_of(outlet_id, downstream))
        if not inside.any():
            continue
        if not measured[inside].all():  # the conditioning filled a hole of the DEM
            holed += 1
            continue
        mask = inside.reshape(values.shape)
        geometry = outline_of(mask, dem.transform)
        area_m2 = float(geometry.area)
        if area_m2 < min_area * M2_PER_KM2:
            continue
        flat = row * values.shape[1] + col
        if headwater and not 1 <= int(orders[flat]) <= max_strahler:
            continue
        rows.append(
            {
                "outlet_id": outlet_id,
                "area": area_m2,
                "x_outlet": float(dem.transform[2] + (col + 0.5) * a),
                "y_outlet": float(dem.transform[5] + (row + 0.5) * e),
                "strahler": int(orders[flat]),
                "geometry": geometry,
            }
        )
    if holed:
        warnings.warn(
            f"{holed} catchments hold cells without altitude and are left out", stacklevel=2
        )
    if not rows:
        raise TerrainError(
            "no delineated catchment reaches the requested minimum area and Strahler "
            f"order. Lower min_area or raise max_strahler ({max_strahler})",
            code="E1002",
        )
    if headwater:
        rows = _headwater_choice(
            rows,
            target_km2 * M2_PER_KM2,
            tolerance=tolerance,
            min_ratio=min_ratio,
            max_overlap=max_overlap,
        )
        if not rows:
            raise TerrainError(
                "no headwater catchment stays inside the target window without "
                "overlap. Widen tolerance, lower min_ratio or raise max_overlap",
                code="E1002",
            )

    rows.sort(key=lambda row: -row["area"])
    return gpd.GeoDataFrame(
        {
            "site": [f"catchment_{index:03d}" for index in range(1, len(rows) + 1)],
            "area": [row["area"] for row in rows],
            "x_outlet": [row["x_outlet"] for row in rows],
            "y_outlet": [row["y_outlet"] for row in rows],
            "strahler": [row["strahler"] for row in rows],
            "geometry": [row["geometry"] for row in rows],
        },
        crs=dem.crs,
    )


def scan_figure(catchments: Any, dem: Raster | str | Path) -> Any:
    """The map of the catchments and their outlets over the relief of the DEM: a
    hillshade of the DEM, the polygon outlines and a marker per outlet, axes in m of
    the CRS of the DEM. Returns the `matplotlib.figure.Figure`, no pyplot state."""
    from matplotlib.colors import LightSource
    from matplotlib.figure import Figure

    dem = _as_raster(dem)
    a, _, c, _, e, f = dem.transform
    rows, cols = dem.shape
    shade = LightSource(azdeg=315, altdeg=45).hillshade(
        np.nan_to_num(dem.values, nan=0.0), vert_exag=3.0
    )
    fig = Figure(figsize=(8.0, 7.0))
    ax = fig.add_subplot(111)
    ax.imshow(shade, extent=(c, c + a * cols, f + e * rows, f), cmap="gray", origin="upper")
    catchments.plot(ax=ax, facecolor="none", edgecolor="#E63F49", linewidth=1.2)
    ax.scatter(catchments["x_outlet"], catchments["y_outlet"], marker="o", s=28, color="#8E142F")
    ax.set_xlabel("x (m)")
    ax.set_ylabel("y (m)")
    ax.set_title(f"{len(catchments)} catchments")
    ax.set_aspect("equal")
    return fig
