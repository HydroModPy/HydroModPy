"""Climate records on periods and cells: station means, grids, stations, scenario, closure.

A record is a `data.source.Record` (a series at a point) or a `Gridded` (pixels on 1-D axes,
nodata as NaN). Values go to the periods of the run, then to the cell centres, with the
multiplier order of the v2: the factor on the samples, the unit factor on a grid, and on the
period means of a station. Nothing here reads a file.
"""

from __future__ import annotations

import warnings
from dataclasses import dataclass

import numpy as np

from hydromodpy.errors import ConfigError, DataError
from hydromodpy.grid import Grid, geometry
from hydromodpy.time import TimeAxis, covers, mean_on_periods
from hydromodpy.units import to_si

MIN_CLOSURE_DAYS = 365
_ORIGIN_STEP_M = 1000.0
_IDW_NEIGHBOURS = 16


@dataclass(frozen=True)
class Gridded:
    """Pixels of one variable. `values` is (T, ny, nx) with `stamps`, or (ny, nx) when static."""

    stamps: np.ndarray | None
    x: np.ndarray  # (nx,) pixel centres
    y: np.ndarray  # (ny,) pixel centres
    values: np.ndarray
    crs: str | None = None
    source: str = "the grid"


def gridded_of(source, name: str | None = None) -> Gridded:
    """A `Gridded` from an xarray Dataset (internal unit, nodata NaN) or a `Raster`."""
    if hasattr(source, "transform"):  # a Raster, row 0 at the north
        a, _, c, _, e, f = source.transform
        rows, cols = source.values.shape
        return Gridded(
            None,
            c + (np.arange(cols) + 0.5) * a,
            f + (np.arange(rows) + 0.5) * e,
            np.asarray(source.values, dtype=float),
            source.crs,
        )
    skip = {str(v.attrs.get("grid_mapping")) for v in source.data_vars.values()}
    name = name or next(
        str(n) for n in source.data_vars if str(n) not in skip and len(source[n].dims) >= 2
    )
    da = source[name]
    dims = [str(d) for d in da.dims if d != "time"]
    xd = next((d for d in dims if d in ("x", "lon", "longitude", "easting", "X")), dims[-1])
    yd = next((d for d in dims if d in ("y", "lat", "latitude", "northing", "Y")), dims[-2])
    timed = "time" in da.dims
    da = da.transpose(*(["time"] if timed else []), yd, xd)
    return Gridded(
        np.asarray(da["time"].values, dtype="datetime64[s]") if timed else None,
        np.asarray(da[xd].values, dtype=float),
        np.asarray(da[yd].values, dtype=float),
        np.asarray(da.values, dtype=float),
        source.attrs.get("crs"),
    )


# -- series on periods -----------------------------------------------------------------------


def station_mean(records) -> tuple[np.ndarray, np.ndarray]:
    """The mean of several station series at each stamp, a missing sample left out."""
    if len(records) == 1:
        return records[0].stamps, np.asarray(records[0].values, dtype=float)
    stamps = np.unique(np.concatenate([r.stamps for r in records]))
    table = np.full((len(records), stamps.size), np.nan)
    for row, r in zip(table, records, strict=True):
        row[np.searchsorted(stamps, r.stamps)] = r.values
    return stamps, np.nanmean(table, axis=0)


def on_periods(time: TimeAxis, stamps, values, policy: str = "fail", label: str = "the record"):
    """The record averaged on the periods. `policy` says what an uncovered period does."""
    if policy not in ("fail", "error", "warn", "ignore"):
        raise ConfigError(
            f"coverage_policy = {policy!r} is not fail, warn or ignore: write one of them",
            code="E101",
        )
    if policy != "ignore" and not covers(time, stamps):
        message = (
            f"{label} does not cover every period of the run: no sample is in force at the "
            "start. Extend the record, shorten [simulation.time], or set coverage_policy to "
            "'warn' or 'ignore'"
        )
        if policy == "warn":
            warnings.warn(message, UserWarning, stacklevel=2)
        else:
            raise DataError(message, code="E206")
    return mean_on_periods(time, stamps, values)


def spatial_mean(grid: Gridded) -> tuple[np.ndarray, np.ndarray]:
    """Stamps and the mean of the finite pixels at each stamp, a slice with none refused."""
    stack = grid.values if grid.stamps is not None else grid.values[None]
    flat = stack.reshape(stack.shape[0], -1)
    valid = np.isfinite(flat)
    counts = valid.sum(axis=1)
    if (counts == 0).any():
        raise DataError(
            f"the gridded forcing {grid.source} holds no valid pixel in slice "
            f"{int(np.flatnonzero(counts == 0)[0])}, so it has no spatial mean: "
            "cover the area with valid pixels",
            code="E209",
        )
    means = np.where(valid, flat, 0.0).sum(axis=1) / counts
    stamps = grid.stamps if grid.stamps is not None else np.array(["2000-01-01"], "datetime64[s]")
    return stamps, means


# -- interpolation on cell centres -----------------------------------------------------------


def _idw(points, values, targets, power):
    from scipy.spatial import cKDTree

    k = min(len(points), _IDW_NEIGHBOURS)
    distances, indices = cKDTree(points).query(targets, k=k)
    if k == 1:
        distances, indices = distances.reshape(-1, 1), indices.reshape(-1, 1)
    weights = np.zeros_like(distances, dtype=float)
    np.divide(1.0, np.power(distances, power), out=weights, where=distances > 0)
    exact = distances == 0.0
    has_exact = exact.any(axis=1)
    out = np.zeros(len(targets))
    regular = ~has_exact
    if regular.any():
        w = weights[regular]
        out[regular] = np.sum(w * values[indices[regular]], axis=1) / np.sum(w, axis=1)
    if has_exact.any():
        first = np.argmax(exact[has_exact], axis=1)
        out[has_exact] = values[indices[has_exact][np.arange(first.size), first]]
    return out


def _at(points, values, targets, method, power=2.0):
    """One slice on the target centres. A linear hole takes the nearest value, as in the v2."""
    if method == "idw":
        return _idw(points, values, targets, power)
    from scipy.interpolate import griddata

    out = np.asarray(griddata(points, values, (targets[:, 0], targets[:, 1]), method=method))
    if method != "nearest" and np.isnan(out).any():
        near = griddata(points, values, (targets[:, 0], targets[:, 1]), method="nearest")
        out = np.where(np.isnan(out), near, out)
    return np.nan_to_num(out, nan=0.0)


def _pixels(x, y):
    px, py = np.meshgrid(np.asarray(x, dtype=float), np.asarray(y, dtype=float), indexing="xy")
    return np.column_stack([px.ravel(), py.ravel()])


def _pixel_edges(centres, axis):
    """Ascending pixel edges from the centres of one axis, and whether the axis descends."""
    c = np.asarray(centres, dtype=float).reshape(-1)
    if c.size < 2:
        raise DataError(
            f"interpolation_method 'area' needs two pixel centres along {axis} at least: the "
            "pixel size cannot be read from one",
            code="E209",
        )
    step = np.diff(c)
    descending = bool(np.all(step < 0))
    if not (descending or np.all(step > 0)):
        raise DataError(f"the pixel centres along {axis} are not sorted: sort them", code="E209")
    c = c[::-1] if descending else c
    mid = 0.5 * (c[:-1] + c[1:])
    return np.concatenate([[2.0 * c[0] - mid[0]], mid, [2.0 * c[-1] - mid[-1]]]), descending


def _clip(rings, axis, bound, keep_below):
    """Sutherland-Hodgman clip of every ring by one half-plane, `(n, m, 2)` in and out."""
    n, m = rings.shape[:2]
    value = rings[..., axis]
    inside = value <= bound[:, None] if keep_below else value >= bound[:, None]
    following = np.roll(rings, -1, axis=1)
    following_inside = np.roll(inside, -1, axis=1)
    step = following[..., axis] - value
    t = np.divide(bound[:, None] - value, step, out=np.zeros_like(value), where=step != 0.0)
    crossing = rings + t[..., None] * (following - rings)
    slots = np.stack([crossing, following], axis=2).reshape(n, 2 * m, 2)
    valid = np.stack([inside != following_inside, following_inside], axis=2).reshape(n, 2 * m)
    position = np.cumsum(valid, axis=1) - 1
    count = position[:, -1] + 1
    width = max(int(count.max(initial=0)), 1)
    out = np.zeros((n, width, 2))
    row, col = np.nonzero(valid)
    out[row, position[row, col]] = slots[row, col]
    last = out[np.arange(n), np.maximum(count - 1, 0)]
    beyond = np.arange(width)[None, :] >= count[:, None]
    return np.where(beyond[..., None], last[:, None, :], out)


def area_weights(grid: Grid, x, y):
    """Area each pixel shares with each cell, a sparse (n_cells, ny * nx) in m2."""
    from scipy import sparse

    x, y = np.asarray(x, dtype=float), np.asarray(y, dtype=float)
    padded = geometry(grid).padded.astype(np.int64)
    last = padded[np.arange(padded.shape[0]), (padded >= 0).sum(axis=1) - 1]
    rings = np.asarray(grid.vertices, dtype=float)[np.where(padded >= 0, padded, last[:, None]), :2]
    origin = np.floor(rings.reshape(-1, 2).min(axis=0) / _ORIGIN_STEP_M) * _ORIGIN_STEP_M
    rings = rings - origin
    xe, x_desc = _pixel_edges(x - origin[0], "x")
    ye, y_desc = _pixel_edges(y - origin[1], "y")
    low, high = rings.min(axis=1), rings.max(axis=1)

    def spans(edges, lo, hi):
        n = edges.size - 1
        a = np.clip(np.searchsorted(edges, lo, side="right") - 1, 0, n)
        return a, np.maximum(np.clip(np.searchsorted(edges, hi, side="left"), 0, n), a)

    x0, x1 = spans(xe, low[:, 0], high[:, 0])
    y0, y1 = spans(ye, low[:, 1], high[:, 1])
    width = x1 - x0
    count = width * (y1 - y0)
    cell = np.repeat(np.arange(rings.shape[0]), count)
    rank = np.arange(cell.size) - np.repeat(np.cumsum(count) - count, count)
    ix = x0[cell] + rank % np.maximum(width[cell], 1)
    iy = y0[cell] + rank // np.maximum(width[cell], 1)
    shared = np.empty(cell.size)
    for a in range(0, cell.size, 100_000):
        p = slice(a, a + 100_000)
        centre = np.column_stack(
            [0.5 * (xe[ix[p]] + xe[ix[p] + 1]), 0.5 * (ye[iy[p]] + ye[iy[p] + 1])]
        )
        r = rings[cell[p]] - centre[:, None, :]
        for axis, half in (
            (0, 0.5 * (xe[ix[p] + 1] - xe[ix[p]])),
            (1, 0.5 * (ye[iy[p] + 1] - ye[iy[p]])),
        ):
            r = _clip(r, axis, half, keep_below=True)
            r = _clip(r, axis, -half, keep_below=False)
        nxt = np.roll(r, -1, axis=1)
        shared[p] = 0.5 * np.abs((r[..., 0] * nxt[..., 1] - nxt[..., 0] * r[..., 1]).sum(axis=1))
    col = np.where(x_desc, x.size - 1 - ix, ix)
    row = np.where(y_desc, y.size - 1 - iy, iy)
    kept = shared > 0.0
    return sparse.csr_array(
        (shared[kept], (cell[kept], row[kept] * x.size + col[kept])),
        shape=(rings.shape[0], y.size * x.size),
    )


def area_mean(weights, stack):
    """Area-weighted mean of each slice over each cell, (n_slices, n_cells). NaN if uncovered."""
    flat = np.asarray(stack, dtype=float).reshape(stack.shape[0], -1)
    finite = np.isfinite(flat)
    covered = weights @ finite.T.astype(float)
    total = weights @ np.where(finite, flat, 0.0).T
    mean = np.full(total.shape, np.nan)
    np.divide(total, covered, out=mean, where=covered > 0.0)
    return mean.T


def on_cells(stack, x, y, grid: Grid, method: str):
    """(k, ny, nx) slices on the cell centres of `grid`, shape (k, n_cells)."""
    stack = np.asarray(stack, dtype=float)
    if method == "area":
        out = area_mean(area_weights(grid, x, y), stack)
        gap = np.flatnonzero(np.isnan(out).any(axis=0))
        if gap.size:  # a cell that shares no area with a finite pixel reads the nearest one
            out[:, gap] = np.where(
                np.isnan(out[:, gap]),
                on_cells(stack, x, y, _centres_only(grid, gap), "nearest"),
                out[:, gap],
            )
        return out
    pts, centres = _pixels(x, y), grid.centres
    flat = stack.reshape(stack.shape[0], -1)
    out = np.zeros((flat.shape[0], len(centres)))
    last, index = None, None
    for i, values in enumerate(flat):
        ok = np.isfinite(values)
        if not ok.any():
            continue
        if method == "nearest":
            if last is None or not np.array_equal(ok, last):
                from scipy.spatial import cKDTree

                index, last = cKDTree(pts[ok]).query(centres)[1], ok
            out[i] = values[ok][index]
        else:
            out[i] = _at(pts[ok], values[ok], centres, method)
    return out


def _centres_only(grid: Grid, cells) -> Grid:
    """A throwaway grid that holds only the centres of some cells, for a nearest read."""
    return Grid(grid.vertices, grid.cells[cells], grid.centres[cells], grid.engine, crs=grid.crs)


def _same_crs(left, right) -> bool:
    from pyproj import CRS
    from pyproj.exceptions import CRSError

    if str(left).strip().upper() == str(right).strip().upper():
        return True
    try:
        a, b = CRS.from_user_input(str(left)), CRS.from_user_input(str(right))
    except CRSError:
        return True  # a label that places nothing on the Earth cannot be compared
    return a.equals(b, ignore_axis_order=True) or (
        a.to_epsg() is not None and a.to_epsg() == b.to_epsg()
    )


def _refuse_another_crs(name: str, found, grid: Grid, what: str) -> None:
    if found and grid.crs and not _same_crs(found, grid.crs):
        raise DataError(
            f"the {what} {name} is in {found} and the mesh in {grid.crs}. A forcing is never "
            f"reprojected, so each cell would read another place: reproject it to {grid.crs}, "
            f"or build the mesh in {found}",
            code="E209",
        )


def _refuse_nodata(stack, x, y, grid: Grid, method: str, name: str) -> None:
    """Refuse a slice with no valid pixel, and a cell that reads a nodata pixel."""
    nodata = ~np.isfinite(stack.reshape(stack.shape[0], -1))
    if method == "linear" and min(len(x), len(y)) < 2:
        raise DataError(
            f"the gridded forcing {name} has {len(y)} row(s) and {len(x)} column(s): 'linear' "
            "needs two of each, use 'nearest', 'idw' or 'area'",
            code="E209",
        )
    if not nodata.any():
        return
    if nodata.all(axis=1).any():
        raise DataError(f"the gridded forcing {name} holds no valid pixel in a slice", code="E209")
    from scipy import sparse
    from scipy.spatial import cKDTree

    pts, centres = _pixels(x, y), grid.centres
    tree = cKDTree(pts)
    distance, nearest = tree.query(centres)
    rows, cols = [np.arange(len(centres))], [nearest]
    if method == "area":
        over = area_weights(grid, x, y).tocoo()
        rows.append(over.row)
        cols.append(over.col)
    elif method == "idw":
        k = min(len(pts), _IDW_NEIGHBOURS)
        near = tree.query(centres, k=k)[1].reshape(len(centres), k)
        apart = np.flatnonzero(distance > 0.0)
        rows.append(np.repeat(apart, k))
        cols.append(near[apart].ravel())
    elif method == "linear" and len(pts) >= 3:
        from scipy.spatial import Delaunay

        tri = Delaunay(pts)
        simplex = tri.find_simplex(centres)
        inside = np.flatnonzero((simplex >= 0) & (distance > 0.0))
        rows.append(np.repeat(inside, 3))
        cols.append(tri.simplices[simplex[inside]].ravel())
    row, col = np.concatenate(rows), np.concatenate(cols)
    read = sparse.csr_array((np.ones(row.size), (row, col)), shape=(len(centres), len(pts)))
    used = np.flatnonzero(nodata.any(axis=0))
    hit = (read[:, used] @ nodata[:, used].T.astype(float)) > 0.0
    if hit.any():
        raise DataError(
            f"the gridded forcing {name} has a nodata pixel under {int(hit.any(axis=1).sum())} "
            f"cell(s), first cell {int(np.flatnonzero(hit.any(axis=1))[0])}: cover the model "
            "domain with valid pixels",
            code="E209",
        )


def grids_on_cells(
    grids,
    time: TimeAxis,
    grid: Grid,
    method: str = "nearest",
    factor: float = 1.0,
    policy="fail",
    peak_label=None,
):
    """(nper, n_cells) rates in m/s of gridded records in mm/day, several records by equal weights.

    Order: pixels times `factor`, mean on the periods (NaN stays NaN), interpolation, unit.
    `peak_label` refuses a spatial mean beyond any daily rainfall, the mark of a wrong unit.
    """
    unit = to_si(1.0, "mm/day", "velocity")
    total = np.zeros((time.ends.size, grid.n_cells))
    for g in grids:
        _refuse_another_crs(g.source, g.crs, grid, "grid")
        pixels = g.values * factor if factor != 1.0 else g.values
        if g.stamps is None:
            read = pixels[None]
        else:
            read = on_periods(time, g.stamps, pixels, policy, f"the grid {g.source}")
        _refuse_nodata(read, g.x, g.y, grid, method, g.source)
        if peak_label is not None:
            _, means = spatial_mean(Gridded(g.stamps, g.x, g.y, pixels, g.crs, g.source))
            peak = float(np.nanmax(np.abs(means)))  # the grids are in mm/day
            if peak > 1000.0:
                raise DataError(
                    f"{peak_label} reaches {peak:g} mm/day, beyond any daily rainfall: check the unit it is written in (units, or source_unit for a grid).",
                    code="E209",
                )
        out = on_cells(read, g.x, g.y, grid, method)
        if g.stamps is None:
            out = np.repeat(out, time.ends.size, axis=0)
        total = total + out * unit
    return total / len(grids)


def stations_on_cells(
    records,
    time: TimeAxis,
    grid: Grid,
    method: str = "nearest",
    factor: float = 1.0,
    policy="fail",
    power: float = 2.0,
):
    """(nper, n_cells) rates in m/s of located stations, each station read at the cell centres."""
    if method == "area":
        raise ConfigError(
            "interpolation_method 'area' weighs the pixels of a grid, and a station has none: "
            "use 'nearest', 'linear' or 'idw'",
            code="E101",
        )
    for r in records:
        _refuse_another_crs(r.station_id or "?", r.crs, grid, "station")
    means = np.array(
        [
            on_periods(
                time,
                r.stamps,
                np.asarray(r.values, dtype=float) * factor,
                policy,
                f"the station {r.station_id}",
            )
            for r in records
        ]
    )
    if not np.isfinite(means).all():
        raise DataError(
            f"Coverage check failed for the station forcing: the period means of station {records[int(np.flatnonzero(~np.isfinite(means).all(axis=0))[0])].station_id} contain non-finite values.",
            code="E209",
        )
    units = np.array([to_si(1.0, r.unit, "velocity") for r in records])
    xy = np.array([[r.x, r.y] for r in records], dtype=float)
    return np.array(
        [_at(xy, means[:, k] * units, grid.centres, method, power) for k in range(means.shape[1])]
    )


def grid_series(g: Gridded, cell: Grid) -> tuple[np.ndarray, np.ndarray]:
    """Stamps and the mean of a gridded record over the one cell of a lumped mesh, area weighted."""
    stack = g.values if g.stamps is not None else g.values[None]
    stamps = g.stamps if g.stamps is not None else np.array(["2000-01-01"], "datetime64[s]")
    return stamps, area_mean(area_weights(cell, g.x, g.y), stack)[:, 0]


# -- scenario and volume closure -------------------------------------------------------------


def scenario(values, stamps, dry_years=(), repeat=0, start=None):
    """The mean year month by month of `values` (T, N) on `stamps`, with dry years in a row."""
    stamps = np.asarray(stamps, dtype="datetime64[s]")
    month = stamps.astype("datetime64[M]").astype(int) % 12
    year = stamps.astype("datetime64[Y]").astype(int) + 1970
    values = np.asarray(values, dtype=float)
    if np.unique(month).size < 12:
        raise DataError(
            f"[flow.sinks_sources.recharge.scenario] builds a mean year month by month, and the "
            f"loaded recharge covers {np.unique(month).size} of the 12 months: load a whole year "
            "at least",
            code="E209",
        )
    out = np.vstack([values[month == m].mean(axis=0) for m in range(12)])[month]
    if dry_years:
        in_dry = np.isin(year, dry_years)
        missing = sorted(set(dry_years) - set(year[in_dry]))
        if missing:
            raise DataError(
                f"[flow.sinks_sources.recharge.scenario] dry_years names {missing}, which the "
                "loaded recharge does not cover: load the recharge over those years",
                code="E209",
            )
        dry = np.vstack([values[in_dry & (month == m)].mean(axis=0) for m in range(12)])
        row = (year >= start) & (year < start + repeat)
        if not row.any():
            raise DataError(
                f"[flow.sinks_sources.recharge.scenario] puts the dry years from {start}, and "
                f"the run covers {year.min()} to {year.max()}: start the dry years inside the run",
                code="E209",
            )
        out[row] = dry[month[row]]
    return out


def _on_days(days, series):
    out = np.full(days.size, np.nan)
    stamps = np.asarray(series[0], dtype="datetime64[D]")
    at = np.clip(np.searchsorted(stamps, days), 0, stamps.size - 1)
    hit = stamps[at] == days
    out[hit] = np.asarray(series[1], dtype=float)[at[hit]]
    return out


def closure_factor(first, last, gauge, recharge, runoff=None) -> float:
    """F = mean(gauge) / mean(recharge + runoff) on the days of [first, last] where all are finite.

    Each series is (stamps, mm/day). A runoff that is not loaded counts as zero.
    """
    days = np.arange(np.datetime64(first, "D"), np.datetime64(last, "D") + 1)
    g, r = _on_days(days, gauge), _on_days(days, recharge)
    q = np.zeros(days.size) if runoff is None else _on_days(days, runoff)
    ok = np.isfinite(g) & np.isfinite(r) & np.isfinite(q)
    if ok.sum() < MIN_CLOSURE_DAYS:
        raise DataError(
            f"[data.volume_closure] cannot compute F: only {int(ok.sum())} days of {first} to "
            f"{last} hold a gauge, a recharge and a runoff, and F needs {MIN_CLOSURE_DAYS}. "
            "Widen window, load the series over more years, or write factor = <number>",
            code="E206",
        )
    gauge_mean, forcing_mean = float(g[ok].mean()), float((r[ok] + q[ok]).mean())
    factor = gauge_mean / forcing_mean if forcing_mean > 0.0 else float("nan")
    if not (np.isfinite(factor) and factor > 0.0):
        raise DataError(
            f"[data.volume_closure] computed F = {factor} from a gauge of {gauge_mean:.3g} mm/day "
            f"and a forcing of {forcing_mean:.3g} mm/day: both means must be positive. Check "
            "the units of the loaded series, or write factor = <number>",
            code="E209",
        )
    return factor
