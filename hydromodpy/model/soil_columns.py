"""Soil columns of the forcing grid: capacity classes, catchment weights and soil maps.

A forcing grid of ``ny * nx`` cells is represented either as one uniform column per cell
or as up to ``capacity.classes`` equal-count available-water-capacity (RU) classes per
cell, sampled from the pixels of a capacity raster (mm) inside the catchment outline. Each
column carries:

- ``cell_fraction``: share of its forcing cell covered by the class (sums to 1 per cell),
- ``basin_weight``: ``cell_fraction * cell_weight`` (sums to 1 over the catchment),
- ``ru_shape``: class mean capacity divided by the basin mean capacity, so
  ``sum(basin_weight * ru_shape) = 1`` and scaling by scalar ``ru`` preserves the basin mean.

Auxiliary spatial maps (``SOILMAPS``: impervious fraction, SCS curve number AMC II,
infiltration ratio) are averaged per forcing cell over pixels inside the catchment outline.
Coordinates and extents are in the model CRS (metres).
"""

from __future__ import annotations

from dataclasses import dataclass, replace

import numpy as np

from hydromodpy.errors import DataError
from hydromodpy.terrain.dem import Raster


# %% columns
@dataclass(frozen=True)
class SoilColumns:
    """Geometry, weights and optional raster properties of the soil columns.

    Parameters
    ----------
    cell_index : np.ndarray
        Flat (y, x) index of the forcing cell of each column, (N,).
    class_index : np.ndarray
        Capacity class inside the cell, 0 when uniform, (N,).
    x : np.ndarray
        Easting of the cell centre of each column, model CRS, (N,).
    y : np.ndarray
        Northing of the cell centre of each column, model CRS, (N,).
    ru_shape : np.ndarray
        Class capacity over basin mean capacity, 1.0 when uniform, (N,).
    cell_fraction : np.ndarray
        Share of its forcing cell each column covers, summing to 1 per cell, (N,).
    basin_weight : np.ndarray
        Share of the catchment each column covers, summing to 1, (N,).
    raster_mean_mm : float | None, optional
        Basin mean capacity of the raster in mm, None without a raster.
    impervious : np.ndarray | None, optional
        Sealed share of each column, None without a map.
    curve_number : np.ndarray | None, optional
        Curve number (AMC II) of each column, None without a map.
    infiltration_ratio : np.ndarray | None, optional
        Infiltration ratio of each column, None without a map.
    """

    cell_index: np.ndarray  # (N,) int, flat (y, x) index of the forcing cell
    class_index: np.ndarray  # (N,) int, capacity class inside the cell (0 if uniform)
    x: np.ndarray  # (N,) cell centre easting, model CRS
    y: np.ndarray  # (N,) cell centre northing, model CRS
    ru_shape: np.ndarray  # (N,) class capacity / basin mean capacity (1.0 if uniform)
    cell_fraction: np.ndarray  # (N,) share of its cell covered (sums to 1 per cell)
    basin_weight: np.ndarray  # (N,) share of the catchment covered (sums to 1)
    raster_mean_mm: float | None = None
    impervious: np.ndarray | None = None
    curve_number: np.ndarray | None = None
    infiltration_ratio: np.ndarray | None = None


def cell_weights(x: np.ndarray, y: np.ndarray, outline: object | None) -> np.ndarray:
    """Catchment area share of each forcing cell in row-major order, summing to 1.

    Equal shares without an outline. A grid that misses the catchment is refused.

    Parameters
    ----------
    x : np.ndarray
        Easting of the forcing cell centres, (nx,).
    y : np.ndarray
        Northing of the forcing cell centres, (ny,).
    outline : object | None
        Catchment polygon (shapely), None for equal shares.

    Returns
    -------
    np.ndarray
        Share of the catchment in each forcing cell, row-major, summing to 1.

    Raises
    ------
    DataError
        When the grid does not touch the catchment (E209).
    """
    import shapely

    n = y.size * x.size
    if outline is None or n == 1:
        return np.full(n, 1.0 / n)
    dx, dy = _grid_steps(x, y, None)
    cx, cy = np.tile(x, y.size), np.repeat(y, x.size)
    cells = shapely.box(cx - dx / 2, cy - dy / 2, cx + dx / 2, cy + dy / 2)
    areas = shapely.area(shapely.intersection(cells, outline))
    if not areas.sum() > 0.0:
        raise DataError(
            "the forcing grid does not touch the catchment, check its CRS and its extent",
            code="E209",
        )
    return areas / areas.sum()


def uniform_columns(x: np.ndarray, y: np.ndarray, weights: np.ndarray) -> SoilColumns:
    """One uniform soil column per forcing cell when no capacity raster is given.

    Parameters
    ----------
    x : np.ndarray
        Easting of the forcing cell centres, (nx,). From `model.soil.weather_grids`.
    y : np.ndarray
        Northing of the forcing cell centres, (ny,). From `model.soil.weather_grids`.
    weights : np.ndarray
        Share of the catchment in each forcing cell, from `model.soil_columns.cell_weights`.

    Returns
    -------
    SoilColumns
        One column per forcing cell.
    """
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
    outline: object | None,
    n_classes: int = 10,
) -> SoilColumns:
    """Partition each forcing cell into up to ``n_classes`` equal-count RU classes (mm).

    Only the pixels inside ``outline`` count. A cell without any takes the classes of the whole
    catchment.

    Parameters
    ----------
    capacity : Raster
        Raster of available water capacity in mm. From `model.soil._capacity_raster`.
    x : np.ndarray
        Easting of the forcing cell centres, in `crs`. From `model.soil.weather_grids`.
    y : np.ndarray
        Northing of the forcing cell centres, in `crs`. From `model.soil.weather_grids`.
    crs : str
        CRS of the forcing grid. From `Site.crs`.
    bbox : tuple[float, float, float, float] | None
        Extent (xmin, ymin, xmax, ymax) that gives the cell size of a 1x1 grid, None otherwise. From
        `Site.bounds`.
    weights : np.ndarray
        Share of the catchment in each forcing cell, from `model.soil_columns.cell_weights`.
    outline : object | None
        Catchment polygon (shapely), None to keep all pixels of the grid. Set in
        `model.soil.soil_of`.
    n_classes : int, optional
        Most classes per forcing cell, each with an equal number of pixels. From
        `SoilCapacity.classes`.

    Returns
    -------
    SoilColumns
        Columns with their capacity shape and the basin mean capacity.

    Raises
    ------
    DataError
        When the raster holds negative values, misses the catchment or a forcing cell it reaches, or
        averages 0 mm (E201).
    """
    from shapely import contains_xy

    dx, dy = _grid_steps(x, y, bbox)
    px, py, values = _raster_pixels(
        capacity, crs, (x.min() - dx, y.min() - dy, x.max() + dx, y.max() + dy)
    )
    nx, n_cells = x.size, y.size * x.size
    ix = _nearest_center(px, x, dx)
    iy = _nearest_center(py, y, dy)
    inside = (np.abs(px - x[ix]) <= dx / 2) & (np.abs(py - y[iy]) <= dy / 2)
    in_grid = np.bincount((iy * nx + ix)[inside], minlength=n_cells)
    for c in np.flatnonzero((in_grid == 0) & (weights > 0.0)):
        iy_c, ix_c = divmod(int(c), nx)
        raise DataError(
            f"[data.soil_capacity] has no valid pixel in forcing cell ({x[ix_c]:.0f}, {y[iy_c]:.0f}), "
            "extend the raster or narrow the forcing extent",
            code="E201",
        )
    if outline is not None:
        inside &= contains_xy(outline, px, py)
    inside_values = values[inside]
    if inside_values.size == 0:
        raise DataError(
            "[data.soil_capacity] has no valid pixel inside the catchment, extend the raster",
            code="E201",
        )
    if (inside_values < 0).any():
        raise DataError(
            f"[data.soil_capacity] contains negative values (min {float(inside_values.min()):g} mm), "
            "check the raster and its nodata value",
            code="E201",
        )
    cell_of_pixel = np.where(inside, iy * nx + ix, -1)
    order = np.argsort(cell_of_pixel, kind="stable")
    sorted_values = values[order]
    bounds = np.searchsorted(cell_of_pixel[order], np.arange(n_cells + 1))

    cell_idx, class_idx, col_x, col_y, fraction, class_mean = [], [], [], [], [], []
    for c in range(n_cells):
        pixels = sorted_values[bounds[c] : bounds[c + 1]]
        iy_c, ix_c = divmod(c, nx)
        if pixels.size == 0:
            pixels = inside_values
        groups = [g for g in np.array_split(np.sort(pixels), n_classes) if g.size > 0]
        for j, group in enumerate(groups):
            cell_idx.append(c)
            class_idx.append(j)
            col_x.append(float(x[ix_c]))
            col_y.append(float(y[iy_c]))
            fraction.append(group.size / pixels.size)
            class_mean.append(float(group.mean()))

    cell_arr = np.asarray(cell_idx, dtype=np.int64)
    frac_arr = np.asarray(fraction, dtype=np.float64)
    mean_arr = np.asarray(class_mean, dtype=np.float64)
    basin_weight = frac_arr * weights[cell_arr]
    raster_mean = float(np.sum(basin_weight * mean_arr))
    if raster_mean == 0.0:
        raise DataError(
            "[data.soil_capacity] averages 0 mm over the catchment, check the raster or remove it",
            code="E201",
        )
    return SoilColumns(
        cell_index=cell_arr,
        class_index=np.asarray(class_idx, dtype=np.int64),
        x=np.asarray(col_x, dtype=np.float64),
        y=np.asarray(col_y, dtype=np.float64),
        ru_shape=mean_arr / raster_mean,
        cell_fraction=frac_arr,
        basin_weight=basin_weight,
        raster_mean_mm=raster_mean,
    )


# %% maps on the columns
def catchment_cell_means(
    raster: Raster,
    name: str,
    x: np.ndarray,
    y: np.ndarray,
    crs: str,
    bbox: tuple[float, float, float, float] | None,
    outline: object | None,
) -> np.ndarray:
    """Mean of a soil map over each forcing cell inside ``outline``, row-major flat.

    Cells outside the catchment take the catchment mean and carry zero basin weight.

    Parameters
    ----------
    raster : Raster
        Soil map. Set in `model.soil.compute_soil`.
    name : str
        Map family, a key of `SOILMAPS`. Set in `model.soil.compute_soil`.
    x : np.ndarray
        Easting of the forcing cell centres, in `crs`. From `model.soil.weather_grids`.
    y : np.ndarray
        Northing of the forcing cell centres, in `crs`. From `model.soil.weather_grids`.
    crs : str
        CRS of the forcing grid. From `Site.crs`.
    bbox : tuple[float, float, float, float] | None
        Extent (xmin, ymin, xmax, ymax) that gives the cell size of a 1x1 grid, None otherwise. From
        `Site.bounds`.
    outline : object | None
        Catchment polygon (shapely), None to keep all pixels of the grid. Set in
        `model.soil.soil_of`.

    Returns
    -------
    np.ndarray
        Mean of each forcing cell, row-major, the catchment mean for a cell without pixels.

    Raises
    ------
    DataError
        When no pixel is inside or a mean is outside the range of the map (E201).
    """
    from shapely import contains_xy

    _, low, high, label = SOILMAPS[name]
    dx, dy = _grid_steps(x, y, bbox)
    px, py, values = _raster_pixels(
        raster, crs, (x.min() - dx, y.min() - dy, x.max() + dx, y.max() + dy)
    )
    ix = _nearest_center(px, x, dx)
    iy = _nearest_center(py, y, dy)
    keep = (np.abs(px - x[ix]) <= dx / 2) & (np.abs(py - y[iy]) <= dy / 2)
    if outline is not None:
        keep &= contains_xy(outline, px, py)
    if not keep.any():
        raise DataError(
            f"[data.{name}] has no valid pixel inside the catchment and forcing grid, extend the raster",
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
            f"[data.{name}] cell means ({means.min():g} to {means.max():g}) lie outside "
            f"[{low:g}, {high:g}] for {label}, check the raster and units",
            code="E201",
        )
    return means


def with_maps(columns: SoilColumns, maps: dict[str, np.ndarray | None]) -> SoilColumns:
    """Attach per-cell map arrays to each column via ``columns.cell_index``.

    Parameters
    ----------
    columns : SoilColumns
        Columns of the forcing grid. Set in `model.soil.compute_soil`.
    maps : dict[str, np.ndarray | None]
        Value of each forcing cell by field name, None for a map that is not given. Set in
        `model.soil.compute_soil`.

    Returns
    -------
    SoilColumns
        Columns with the map values on each column.
    """
    return replace(
        columns,
        **{n: None if v is None else v[columns.cell_index] for n, v in maps.items()},
    )


def aggregate_to_cells(values_tn: np.ndarray, columns: SoilColumns, n_cells: int) -> np.ndarray:
    """Area-weighted sum of column values ``(T, N)`` back onto forcing cells ``(T, n_cells)``.

    Parameters
    ----------
    values_tn : np.ndarray
        Value per day and column, (T, N). From `model.soil.column_balance`.
    columns : SoilColumns
        Columns with their forcing cell and `cell_fraction`.
    n_cells : int
        Number of forcing cells.

    Returns
    -------
    np.ndarray
        Area-weighted values per forcing cell, (T, n_cells).
    """
    weighted = (values_tn * columns.cell_fraction).T
    out = np.zeros((n_cells, values_tn.shape[0]), dtype=np.float64)
    np.add.at(out, columns.cell_index, weighted)
    return out.T


# %% the pixels of a map
def _grid_steps(
    x: np.ndarray, y: np.ndarray, bbox: tuple[float, float, float, float] | None
) -> tuple[float, float]:
    """Return ``(dx, dy)`` of the regular forcing grid, falling back to ``bbox`` for 1x1.

    Parameters
    ----------
    x : np.ndarray
        Easting of the forcing cell centres.
    y : np.ndarray
        Northing of the forcing cell centres.
    bbox : tuple[float, float, float, float] | None
        Extent (xmin, ymin, xmax, ymax) read for a 1x1 grid, None without one. From `Site.bounds`.

    Returns
    -------
    dx : float
        Cell size along x.
    dy : float
        Cell size along y.

    Raises
    ------
    DataError
        When a 1x1 grid has no `bbox` (E201).
    """
    dx = float(abs(x[1] - x[0])) if x.size > 1 else None
    dy = float(abs(y[1] - y[0])) if y.size > 1 else None
    if dx is None and dy is None:
        if bbox is None:
            raise DataError("a 1x1 forcing grid has no cell size, pass bbox", code="E201")
        return float(bbox[2] - bbox[0]), float(bbox[3] - bbox[1])
    return (dy, dy) if dx is None else (dx, dx) if dy is None else (dx, dy)


def _nearest_center(values: np.ndarray, centers: np.ndarray, step: float) -> np.ndarray:
    """Index in regular 1-D ``centers`` (ascending or descending) nearest each coordinate.

    Parameters
    ----------
    values : np.ndarray
        Coordinates to place. From `model.soil_columns._raster_pixels`.
    centers : np.ndarray
        Regular 1D centres, ascending or descending. From `model.soil.weather_grids`.
    step : float
        Spacing of the centres. From `model.soil_columns._grid_steps`.

    Returns
    -------
    np.ndarray
        Index of the nearest centre of each value, clipped to the grid.
    """
    order = np.argsort(centers)
    # Direct division avoids allocating an (n_pixels, n_centers) matrix on fine rasters.
    k = np.rint((values - centers[order[0]]) / step).astype(np.int64)
    return order[np.clip(k, 0, centers.size - 1)]


def _raster_pixels(
    raster: Raster, crs: str, within: tuple[float, float, float, float]
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Valid pixel centres in ``crs`` and their float64 values inside bounding box ``within``.

    Parameters
    ----------
    raster : Raster
        Raster to read. From `model.soil._capacity_raster` or set in `model.soil.compute_soil`.
    crs : str
        CRS of the returned coordinates. From `Site.crs`.
    within : tuple[float, float, float, float]
        Box (xmin, ymin, xmax, ymax) in `crs` that limits the pixels read. Set in
        `model.soil_columns.capacity_classes` or `model.soil_columns.catchment_cell_means`.

    Returns
    -------
    px : np.ndarray
        x of each valid pixel centre, in `crs`.
    py : np.ndarray
        y of each valid pixel centre, in `crs`.
    values : np.ndarray
        Pixel values, float64.
    """
    from pyproj import CRS, Transformer

    a, b, c, d, e, f = raster.transform
    same = CRS.from_user_input(raster.crs) == CRS.from_user_input(crs)
    box = (
        within
        if same
        else Transformer.from_crs(crs, raster.crs, always_xy=True).transform_bounds(*within)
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
        px, py = (
            np.asarray(v, dtype=np.float64)
            for v in Transformer.from_crs(raster.crs, crs, always_xy=True).transform(px, py)
        )
    return px, py, values


SOILMAPS = {
    "impervious": ("impervious_fraction", 0.0, 0.95, "sealed area share (0-0.95)"),
    "curve_number": ("curve_number", 30.0, 98.0, "AMC II curve number (30-98)"),
    "infiltration_ratio": ("infiltration_ratio", 0.0, 1.0, "infiltration ratio (0-1)"),
}
"""Auxiliary soil maps: data family -> (soil option replaced, min, max, label)."""
