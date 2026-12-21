"""The soil columns: capacity classes inside each forcing cell, and their catchment weights.

One column per forcing cell, or one per capacity class inside each cell when a capacity
raster is given, weighed by its share of the catchment. The sealed share, the curve number
and the infiltration ratio can come from a raster too (`SOILMAPS`). A raster is a `Raster`
in memory and a catchment a shapely geometry, both in the CRS of the model.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

import numpy as np

from hydromodpy.errors import DataError
from hydromodpy.terrain.dem import Raster

# On a SoilGrids capacity raster of the Nancon, 1985-2020, ten classes stay within
# 1 mm/year of fifty on the mean recharge.
RU_CLASSES_PER_CELL = 10


@dataclass(frozen=True)
class SoilColumns:
    """Where each soil column sits and what it holds."""

    cell_index: np.ndarray  # (N,) int, flat (y, x) index of its forcing cell
    class_index: np.ndarray  # (N,) int, capacity class inside the cell, 0 without raster
    x: np.ndarray  # (N,) cell centre, CRS of the run
    y: np.ndarray  # (N,)
    ru_shape: np.ndarray  # (N,) class capacity / mean capacity, 1.0 without raster
    cell_fraction: np.ndarray  # (N,) share of its cell the column covers, sums to 1 per cell
    basin_weight: np.ndarray  # (N,) cell_fraction x cell weight, sums to 1
    raster_mean_mm: float | None = None  # basin mean of the capacity raster
    impervious: np.ndarray | None = None  # (N,) sealed share of the raster, None without
    curve_number: np.ndarray | None = None  # (N,) curve number of the raster, None without
    infiltration_ratio: np.ndarray | None = None  # (N,) share sent on, None without


def raster_pixels(
    raster: Raster, crs: str, within: tuple[float, float, float, float]
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Valid pixel centres in `crs` with their values, for the part of the raster in `within`.

    A world map holds billions of pixels and a basin needs a few, so only the rows and
    columns that cover the box are read; a pixel outside the cells is dropped by the caller.
    """
    from pyproj import CRS, Transformer

    a, b, c, d, e, f = raster.transform
    same = CRS.from_user_input(raster.crs) == CRS.from_user_input(crs)
    box = (
        within
        if same
        else Transformer.from_crs(crs, raster.crs, always_xy=True).transform_bounds(
            *within, densify_pts=21
        )
    )
    rows, cols = raster.values.shape
    col0, col1 = sorted(((box[0] - c) / a, (box[2] - c) / a))
    row0, row1 = sorted(((box[1] - f) / e, (box[3] - f) / e))
    c0, c1 = max(int(np.floor(col0)), 0), min(int(np.ceil(col1)), cols)
    r0, r1 = max(int(np.floor(row0)), 0), min(int(np.ceil(row1)), rows)
    band = raster.values[r0:r1, c0:c1]
    bad = np.isnan(band) if band.dtype.kind == "f" else np.zeros(band.shape, dtype=bool)
    if raster.nodata is not None:
        bad |= band == raster.nodata
    ri, ci = np.where(~bad)
    values = band[ri, ci].astype(np.float64)
    ri, ci = ri + r0, ci + c0
    px = a * (ci + 0.5) + b * (ri + 0.5) + c
    py = d * (ci + 0.5) + e * (ri + 0.5) + f
    if not same:
        transformer = Transformer.from_crs(raster.crs, crs, always_xy=True)
        px, py = (np.asarray(v, dtype=np.float64) for v in transformer.transform(px, py))
    return px, py, values


def grid_steps(
    x: np.ndarray, y: np.ndarray, bbox: tuple[float, float, float, float] | None
) -> tuple[float, float]:
    """(dx, dy) of the forcing grid; a 1x1 grid takes the span of `bbox`."""
    dx = float(abs(x[1] - x[0])) if x.size > 1 else None
    dy = float(abs(y[1] - y[0])) if y.size > 1 else None
    if dx is None and dy is None:
        if bbox is None:
            raise DataError(
                "a 1 x 1 forcing grid has no step: give the bbox of the grid to the soil",
                code="E201",
            )
        return float(bbox[2] - bbox[0]), float(bbox[3] - bbox[1])
    if dx is None:
        return dy, dy
    if dy is None:
        return dx, dx
    return dx, dy


def cell_weights(
    x: np.ndarray,
    y: np.ndarray,
    bbox: tuple[float, float, float, float] | None,
    outline: object | None,
) -> np.ndarray:
    """Weight of each forcing cell in the basin mean, row by row, summing to 1.

    A cell counts by the share of the catchment it holds; without an outline the cells
    count the same.
    """
    from shapely.geometry import box

    equal = np.full(y.size * x.size, 1.0 / (y.size * x.size))
    if outline is None:
        return equal
    dx, dy = grid_steps(x, y, bbox)
    areas = np.array(
        [
            box(cx - dx / 2, cy - dy / 2, cx + dx / 2, cy + dy / 2).intersection(outline).area
            for cy in y
            for cx in x
        ]
    )
    total = float(areas.sum())
    return areas / total if total > 0.0 else equal


def uniform_columns(x: np.ndarray, y: np.ndarray, weights: np.ndarray) -> SoilColumns:
    """One column per cell, without a capacity raster."""
    n = x.size * y.size
    return SoilColumns(
        cell_index=np.arange(n),
        class_index=np.zeros(n, dtype=np.int64),
        x=np.tile(x, y.size),
        y=np.repeat(y, x.size),
        ru_shape=np.ones(n),
        cell_fraction=np.ones(n),
        basin_weight=weights,
    )


def capacity_classes(
    capacity: Raster,
    x: np.ndarray,
    y: np.ndarray,
    crs: str,
    bbox: tuple[float, float, float, float] | None,
    weights: np.ndarray,
    n_classes: int = RU_CLASSES_PER_CELL,
) -> SoilColumns:
    """Spread each forcing cell into capacity classes from the capacity raster."""
    dx, dy = grid_steps(x, y, bbox)
    grid_box = (x.min() - dx, y.min() - dy, x.max() + dx, y.max() + dy)
    px, py, values = raster_pixels(capacity, crs, grid_box)
    ny, nx = y.size, x.size
    n_cells = ny * nx
    ix = np.argmin(np.abs(px[:, None] - x[None, :]), axis=1)
    iy = np.argmin(np.abs(py[:, None] - y[None, :]), axis=1)
    inside = (np.abs(px - x[ix]) <= dx / 2) & (np.abs(py - y[iy]) <= dy / 2)
    inside_values = values[inside]
    if (inside_values < 0).any():
        raise DataError(
            "[data.soil_capacity] holds negative values (down to "
            f"{float(inside_values.min()):g} mm): a soil water capacity is 0 mm or more. "
            "Check the raster and its nodata value.",
            code="E201",
        )
    cell_of_pixel = np.where(inside, iy * nx + ix, -1)
    order = np.argsort(cell_of_pixel, kind="stable")
    sorted_values = values[order]
    bounds = np.searchsorted(cell_of_pixel[order], np.arange(n_cells + 1))

    cell_index, class_index, col_x, col_y, fraction, class_mean = [], [], [], [], [], []
    for c in range(n_cells):
        pixels = sorted_values[bounds[c] : bounds[c + 1]]
        iy_c, ix_c = divmod(c, nx)
        if pixels.size == 0:
            raise DataError(
                "[data.soil_capacity] covers no part of the forcing cell centred on "
                f"x = {x[ix_c]:.0f}, y = {y[iy_c]:.0f}: every cell of the forcing grid needs "
                "soil capacity values. Extend the raster, or narrow the forcing extent.",
                code="E201",
            )
        groups = [g for g in np.array_split(np.sort(pixels), n_classes) if g.size > 0]
        for j, group in enumerate(groups):
            cell_index.append(c)
            class_index.append(j)
            col_x.append(float(x[ix_c]))
            col_y.append(float(y[iy_c]))
            fraction.append(group.size / pixels.size)
            class_mean.append(float(group.mean()))

    cell_index_arr = np.asarray(cell_index, dtype=np.int64)
    fraction_arr = np.asarray(fraction, dtype=np.float64)
    mean_arr = np.asarray(class_mean, dtype=np.float64)
    basin_weight = fraction_arr * weights[cell_index_arr]
    raster_mean = float(np.sum(basin_weight * mean_arr))
    if raster_mean == 0.0:
        raise DataError(
            "[data.soil_capacity] is 0 mm over every forcing cell, so it gives no shape to "
            "spread ru over: check the raster, or remove [data.soil_capacity] to use a "
            "uniform ru.",
            code="E201",
        )
    return SoilColumns(
        cell_index=cell_index_arr,
        class_index=np.asarray(class_index, dtype=np.int64),
        x=np.asarray(col_x, dtype=np.float64),
        y=np.asarray(col_y, dtype=np.float64),
        ru_shape=mean_arr / raster_mean,
        cell_fraction=fraction_arr,
        basin_weight=basin_weight,
        raster_mean_mm=raster_mean,
    )


def nearest_center(values: np.ndarray, centers: np.ndarray, step: float) -> np.ndarray:
    """Index in `centers` (regular, either order) of the centre nearest each value."""
    order = np.argsort(centers)
    k = np.rint((values - centers[order[0]]) / step).astype(np.int64)
    return order[np.clip(k, 0, centers.size - 1)]


def catchment_cell_means(
    raster: Raster,
    name: str,
    x: np.ndarray,
    y: np.ndarray,
    crs: str,
    bbox: tuple[float, float, float, float] | None,
    outline: object | None,
) -> np.ndarray:
    """Mean of the raster over the part of each forcing cell inside the catchment, (y, x) flat.

    Only the pixels inside the outline count; a cell the catchment does not reach takes the
    catchment mean and carries no weight.
    """
    from shapely import contains_xy

    section = f"[data.{name}]"
    _, low, high, label, hint = SOILMAPS[name]
    dx, dy = grid_steps(x, y, bbox)
    px, py, values = raster_pixels(
        raster, crs, (x.min() - dx, y.min() - dy, x.max() + dx, y.max() + dy)
    )
    # The forcing grid is regular, so the cell of a pixel is a division: a 10 m map of a
    # large catchment holds millions of pixels, too many for a pixel-by-cell table.
    ix = nearest_center(px, x, dx)
    iy = nearest_center(py, y, dy)
    keep = (np.abs(px - x[ix]) <= dx / 2) & (np.abs(py - y[iy]) <= dy / 2)
    if outline is not None:
        keep &= contains_xy(outline, px, py)
    if not keep.any():
        raise DataError(
            f"{section} has no pixel inside the catchment and the forcing grid: extend the "
            "raster over the catchment.",
            code="E201",
        )
    cell = iy[keep] * x.size + ix[keep]
    n_cells = x.size * y.size
    counts = np.bincount(cell, minlength=n_cells)
    sums = np.bincount(cell, weights=values[keep], minlength=n_cells)
    means = np.full(n_cells, float(values[keep].mean()))
    means[counts > 0] = sums[counts > 0] / counts[counts > 0]
    if means.min() < low or means.max() > high:
        raise DataError(
            f"{section} averages {means.min():g} to {means.max():g} over the forcing cells, "
            f"outside {low:g} to {high:g} for the {label}: {hint}. Check the raster and its "
            "nodata value.",
            code="E201",
        )
    return means


def with_maps(columns: SoilColumns, maps: dict[str, np.ndarray | None]) -> SoilColumns:
    """`columns` with the cell values of each map handed to its columns."""
    return replace(
        columns,
        **{n: None if v is None else v[columns.cell_index] for n, v in maps.items()},
    )


def aggregate_to_cells(values_tn: np.ndarray, columns: SoilColumns, n_cells: int) -> np.ndarray:
    """Weighted sum of columns back onto their cells, (T, n_cells), in column order."""
    weighted = (values_tn * columns.cell_fraction).T
    out = np.zeros((n_cells, values_tn.shape[0]), dtype=np.float64)
    np.add.at(out, columns.cell_index, weighted)
    return out.T


SOILMAPS = {
    "impervious": (
        "impervious_fraction",
        0.0,
        0.95,
        "sealed share of the area",
        "a column sealed over the upper bound leaves the soil nothing to hold; "
        "a raster in percent is divided by 100 first",
    ),
    "curve_number": (
        "curve_number",
        30.0,
        98.0,
        "soil curve number (AMC II)",
        "it is an AMC II curve number",
    ),
    "infiltration_ratio": (
        "infiltration_ratio",
        0.0,
        1.0,
        "share of the soil excess that reaches the aquifer",
        "it is the share of the soil excess that reaches the aquifer, between 0 and 1",
    ),
}
"""The soil maps by data family: (soil option the map replaces, low, high, label, hint)."""
