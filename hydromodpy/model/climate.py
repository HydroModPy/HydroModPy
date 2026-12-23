"""Climate records mapped onto stress periods and mesh cells, scenarios and volume closure.

Station chronicles (``Record``) and gridded rasters (``Gridded``, pixels on 1-D axes with
NaN nodata) are averaged over stress periods (preserving time-integrated volume), then
projected onto mesh cells by ``nearest``, ``linear``, inverse-distance weighting (``idw``),
or exact polygon-pixel ``area`` weighting (Sutherland-Hodgman clipping in m2). Gridded
inputs in mm/day are converted to SI velocity (m/s).

Also provides monthly mean-year scenario generation with optional dry-year blocks, the
daily basin series of a loaded variable, and the basin volume closure: recharge and runoff
times ``F = mean(Q_gauge) / mean(R + Q_runoff)`` over common days.

`WeatherLimits` holds the values no weather reaches, `InverseDistance` the numbers of `idw`.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date

import numpy as np

from hydromodpy.data.climate import ClosureOptions
from hydromodpy.data.source import Loaded, Record
from hydromodpy.errors import ConfigError, DataError
from hydromodpy.events import warn
from hydromodpy.grid import Grid, geometry
from hydromodpy.model.soil_columns import cell_weights
from hydromodpy.options import Numbers, expert, rises
from hydromodpy.time import TimeAxis, covers, mean_on_periods
from hydromodpy.units import to_si

DAYS_PER_YEAR = 365.25  # mean calendar year length (days)
ORIGIN_STEP_M = 1000.0
RAIN_PHASES = ("precipitation_liquid", "precipitation_solid")
CLIP_CHUNK_SIZE = 100_000


class WeatherLimits(Numbers):
    """[model.weather_limits] the values no daily weather reaches: past them, the unit is wrong."""

    ties = (rises("min_temperature", "max_temperature"),)

    max_rain: float = expert(
        1000.0,
        gt=0.0,
        unit="mm/day",
        description="Largest daily rain or recharge. A larger one is refused, because its record "
        "is most often in another unit. The wettest days on Earth stay near this value.",
    )
    min_peak_rain: float = expert(
        0.5,
        ge=0.0,
        unit="mm/day",
        description="A rain record of a year or more whose wettest day stays under this value is "
        "refused, because it is most often in another unit. Lower it in a desert.",
    )
    max_pet: float = expert(
        30.0,
        gt=0.0,
        unit="mm/day",
        description="Largest daily potential evapotranspiration. A larger one is refused.",
    )
    min_temperature: float = expert(
        -60.0,
        unit="degC",
        description="Lowest daily temperature. A lower one is refused.",
    )
    max_temperature: float = expert(
        60.0,
        unit="degC",
        description="Highest daily temperature. A higher one is refused: it is most often in "
        "kelvin.",
    )


class InverseDistance(Numbers):
    """The numbers of interpolation = "idw", where a cell takes its neighbours by their distance."""

    neighbours: int = expert(
        16,
        ge=1,
        unit="-",
        description="Number of stations or pixels a cell reads, the nearest ones. More of them "
        "give a smoother field.",
    )
    power: float = expert(
        2.0,
        gt=0.0,
        unit="-",
        description="Power of the distance in the weight 1 / d^power. A larger one gives more to "
        "the nearest station.",
    )


@dataclass(frozen=True)
class Gridded:
    """Regular pixel grid of one variable.

    Its values are (T, ny, nx) with `stamps`, or (ny, nx) when static.

    Parameters
    ----------
    stamps : np.ndarray | None
        Date of each slice, (T,), None for a static grid.
    x : np.ndarray
        Pixel centres along x, (nx,).
    y : np.ndarray
        Pixel centres along y, (ny,).
    values : np.ndarray
        Values of the pixels, NaN without data.
    crs : str | None, optional
        CRS of the grid, None when the source declares none.
    source : str, optional
        Name of the grid used in refusals.
    """

    stamps: np.ndarray | None
    x: np.ndarray  # (nx,) pixel centres
    y: np.ndarray  # (ny,) pixel centres
    values: np.ndarray
    crs: str | None = None
    source: str = "the grid"


def gridded_of(source, name: str | None = None) -> Gridded:
    """Build a ``Gridded`` from a ``Raster`` or an xarray Dataset (nodata as NaN).

    Parameters
    ----------
    source : Raster | xr.Dataset
        Raster or dataset of a loaded item. Set in `model.climate.grids_of`.
    name : str | None, optional
        Grid to read in a dataset, None or an unknown name to take its only grid. From
        `Loaded.variable` or set in `model.climate.grids_of`.

    Returns
    -------
    Gridded
        Grid with its pixel centres.

    Raises
    ------
    DataError
        When the dataset holds several grids and none is named `name` (E201).
    """
    if hasattr(source, "transform"):
        a, _, c, _, e, f = source.transform
        rows, cols = source.values.shape
        return Gridded(
            None,
            c + (np.arange(cols) + 0.5) * a,
            f + (np.arange(rows) + 0.5) * e,
            np.asarray(source.values, dtype=float),
            source.crs,
        )
    if name not in source.data_vars:  # a product names its grid its own way
        skip = {str(v.attrs.get("grid_mapping")) for v in source.data_vars.values()}
        grids = [n for n, v in source.data_vars.items() if str(n) not in skip and v.ndim >= 2]
        if len(grids) != 1:
            raise DataError(
                f"the file holds the grids {grids} and none is named {name!r}, keep one",
                code="E201",
            )
        name = grids[0]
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


# -- temporal averaging and spatial mean ----------------------------------------------------


def station_mean(records) -> tuple[np.ndarray, np.ndarray]:
    """Pointwise mean across station records at each union timestamp, ignoring missing samples.

    Parameters
    ----------
    records : Sequence[Record]
        Station records of one variable.

    Returns
    -------
    stamps : np.ndarray
        Union of the record timestamps.
    values : np.ndarray
        Mean of the stations at each timestamp, missing samples ignored.
    """
    if len(records) == 1:
        return records[0].stamps, np.asarray(records[0].values, dtype=float)
    stamps = np.unique(np.concatenate([r.stamps for r in records]))
    table = np.full((len(records), stamps.size), np.nan)
    for row, record in zip(table, records, strict=True):
        row[np.searchsorted(stamps, record.stamps)] = record.values
    return stamps, np.nanmean(table, axis=0)


def on_periods(
    time: TimeAxis, stamps, values, policy: str = "refuse", label: str = "the record"
) -> np.ndarray:
    """Volume-preserving period mean of a dated array; applies ``policy`` on uncovered periods.

    Parameters
    ----------
    time : TimeAxis
        Stress periods of the run.
    stamps : np.ndarray
        Date of each sample.
    values : np.ndarray
        Samples, first axis being time.
    policy : str, optional
        `refuse`, `warn` or `ignore` for an uncovered period, as outside_record of `[run]`.
    label : str, optional
        Name of the record in messages.

    Returns
    -------
    np.ndarray
        Mean of each period, with the unit of `values`.

    Raises
    ------
    ConfigError
        When the policy is unknown (E101).
    DataError
        When a period is not covered and the policy is `refuse` (E206).
    """
    if policy not in ("refuse", "warn", "ignore"):
        raise ConfigError(
            f"outside_record = {policy!r} is unknown, write refuse, warn or ignore", code="E101"
        )
    if policy != "ignore" and not covers(time, stamps):
        msg = (
            f"{label} does not cover every period of [run]; "
            "extend the record, narrow the window, or set [run] outside_record to 'warn' or 'ignore'"
        )
        if policy == "warn":
            warn(msg)
        else:
            raise DataError(msg, code="E206")
    return mean_on_periods(time, stamps, values)


def grids_of(item: Loaded) -> list[Gridded]:
    """The grids of a loaded family, one per product, in the unit of the family.

    The liquid and the solid precipitation of one product are one rain: they add up.

    Parameters
    ----------
    item : Loaded
        Loaded variable.

    Returns
    -------
    list[Gridded]
        One grid per product, liquid and solid precipitation added.

    Raises
    ------
    DataError
        When the two precipitation phases differ in days or pixels, or a file grid cannot be named
        (E201).
    """
    parts, grids = {}, []
    for field in (*item.fields, *item.rasters):
        phase = [name for name in RAIN_PHASES if name in getattr(field, "data_vars", ())]
        if len(phase) == 1:
            parts[phase[0]] = field
        else:
            grids.append(gridded_of(field, item.variable))
    if len(parts) == 2:
        liquid, solid = (gridded_of(parts[name], name) for name in sorted(parts))
        if not np.array_equal(liquid.stamps, solid.stamps) or liquid.values.shape != (
            solid.values.shape
        ):
            raise DataError(
                "the liquid and the solid precipitation are not on the same days and pixels, "
                'ask components = ["total"]',
                code="E201",
            )
        grids.append(replace(liquid, values=liquid.values + solid.values))
    else:
        grids += [gridded_of(field, name) for name, field in parts.items()]
    return grids


def spatial_mean(grid: Gridded, outline: object | None = None) -> tuple[np.ndarray, np.ndarray]:
    """Mean over the catchment per time slice, each pixel weighted by its area in `outline`.

    The no-data pixels are left out, and a slice with no valid pixel is refused. The pixels
    weigh the same without an outline.

    Parameters
    ----------
    grid : Gridded
        Gridded variable, from `model.climate.gridded_of`.
    outline : object | None, optional
        Catchment polygon, None to weigh the pixels equally.

    Returns
    -------
    stamps : np.ndarray
        Date of each slice, a placeholder date for a static grid.
    means : np.ndarray
        Mean of each slice, in the unit of the grid.

    Raises
    ------
    DataError
        When a slice has no valid pixel (E209).
    """
    stack = grid.values if grid.stamps is not None else grid.values[None]
    flat = stack.reshape(stack.shape[0], -1)
    valid = np.isfinite(flat)
    weights = valid * cell_weights(grid.x, grid.y, outline)
    total = weights.sum(axis=1)
    if (total == 0.0).any():
        bad = int(np.flatnonzero(total == 0.0)[0])
        raise DataError(
            f"gridded forcing {grid.source} has no valid pixel in slice {bad}, check coverage",
            code="E209",
        )
    means = (np.where(valid, flat, 0.0) * weights).sum(axis=1) / total
    stamps = grid.stamps if grid.stamps is not None else np.array(["2000-01-01"], "datetime64[s]")
    return stamps, means


def uniform_grid(grid: Gridded, outline: object | None) -> Gridded:
    """The grid with the catchment mean on every pixel, slice by slice.

    Parameters
    ----------
    grid : Gridded
        Gridded variable, from `model.climate.gridded_of`.
    outline : object | None
        Catchment polygon, None to weigh the pixels equally. From `Given.watershed`.

    Returns
    -------
    Gridded
        Grid with the same pixels and dates.
    """
    _, means = spatial_mean(grid, outline)
    values = np.broadcast_to(means[:, None, None], (means.size, grid.y.size, grid.x.size))
    return replace(grid, values=values if grid.stamps is not None else values[0])


def catchment_rate(
    time: TimeAxis,
    source: Loaded | Gridded | None,
    variable: str,
    policy: str,
    outline: object | None = None,
) -> np.ndarray | None:
    """Catchment mean of a water flux (rain, potential evaporation, runoff) per period.

    Returns m/s, (nper,). `source` is a loaded item, read as the mean of its stations in
    their unit, else as the mean of its grids over the catchment `outline`, in mm/day. It
    can also be one daily grid in mm/day (the runoff of the soil balance). None without
    data, and for an undated run, which has no date to read a series at.

    Parameters
    ----------
    time : TimeAxis
        Stress periods of the run. From `Given.time`.
    source : Loaded | Gridded | None
        Loaded item or daily grid in mm/day, None without data. Set in
        `model.model.climate_on_the_aquifer` or `model.model.lake_climate_of`.
    variable : str
        Name of the variable in messages.
    policy : str
        `refuse`, `warn` or `ignore` for an uncovered period, as outside_record of `[run]`. From
        `Given.policy`.
    outline : object | None, optional
        Catchment polygon, None to weigh the pixels equally. From `Given.watershed` or set in
        `model.model.lake_climate_of`.

    Returns
    -------
    np.ndarray | None
        Rate of each period in m/s, (nper,), or None.
    """
    if source is None or not time.dated:
        return None
    label = f"the catchment {variable}"
    if isinstance(source, Loaded) and source.records:
        stamps, values = station_mean(source.records)
        finite = np.isfinite(values)
        values = to_si(values[finite], source.records[0].unit, "velocity")
        return on_periods(time, stamps[finite], values, policy, label)
    grids = grids_of(source) if isinstance(source, Loaded) else [source]
    if not grids:
        return None
    means = [on_periods(time, *spatial_mean(g, outline), policy, label) for g in grids]
    return to_si(np.mean(means, axis=0), "mm/day", "velocity")


def catchment_records(
    grids: list[Gridded], grid: Grid, outline: object, variable: str
) -> tuple[Record, ...]:
    """The area mean of each dated grid over the catchment, as a record in mm/day.

    A pixel without data under the catchment is refused, as on a mesh.

    Parameters
    ----------
    grids : list[Gridded]
        Grids of one variable in mm/day, from `model.climate.grids_of`.
    grid : Grid
        Mesh of the model. From `Given.grid`.
    outline : object
        Catchment polygon. From `Given.watershed`.
    variable : str
        Name of the variable in the records.

    Returns
    -------
    tuple[Record, ...]
        One record per grid.

    Raises
    ------
    DataError
        When a CRS differs from the mesh or a pixel under the catchment has no data (E209).
    """
    records = []
    for g in grids:
        refuse_other_crs(g.source, g.crs, grid.crs, "grid")
        inside = cell_weights(g.x, g.y, outline) > 0.0
        holes = ~np.isfinite(g.values.reshape(g.values.shape[0], -1)[:, inside])
        if holes.any():
            raise DataError(
                f"gridded forcing {g.source} has nodata under the catchment, cover the domain",
                code="E209",
            )
        stamps, values = spatial_mean(g, outline)
        records.append(Record(stamps, values, "mm/day", g.source, variable=variable))
    return tuple(records)


# -- spatial projection onto mesh cells -----------------------------------------------------


def area_weights(grid: Grid, x, y):
    """Compute the overlap area of each mesh cell with each grid pixel.

    The areas are exact, in m2, in a CSR matrix (n_cells, ny * nx).

    Parameters
    ----------
    grid : Grid
        Mesh of the model.
    x : np.ndarray
        Pixel centres along x, in m, sorted. Set in `model.climate.grids_on_cells`.
    y : np.ndarray
        Pixel centres along y, in m, sorted. Set in `model.climate.grids_on_cells`.

    Returns
    -------
    sparse.csr_array
        Overlap areas in m2, (n_cells, ny * nx).
    """
    from scipy import sparse

    x, y = np.asarray(x, dtype=float), np.asarray(y, dtype=float)
    padded = geometry(grid).padded.astype(np.int64)
    last = padded[np.arange(padded.shape[0]), (padded >= 0).sum(axis=1) - 1]
    rings = np.asarray(grid.vertices, dtype=float)[np.where(padded >= 0, padded, last[:, None]), :2]
    # Shift coordinates near the origin to avoid catastrophic cancellation in polygon areas.
    origin = np.floor(rings.reshape(-1, 2).min(axis=0) / ORIGIN_STEP_M) * ORIGIN_STEP_M
    rings = rings - origin
    xe, x_desc = _pixel_edges(x - origin[0], "x")
    ye, y_desc = _pixel_edges(y - origin[1], "y")
    low, high = rings.min(axis=1), rings.max(axis=1)

    def spans(edges, lo, hi):
        """Find the range of pixels each cell box touches along one axis.

        Parameters
        ----------
        edges : np.ndarray
            Ascending pixel edges, in m. From `model.climate._pixel_edges`.
        lo : np.ndarray
            Lower bound of each cell box, in m. Set in `model.climate.area_weights`.
        hi : np.ndarray
            Upper bound of each cell box, in m. Set in `model.climate.area_weights`.

        Returns
        -------
        tuple
            First pixel index and end index of each cell.
        """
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
    for start in range(0, cell.size, CLIP_CHUNK_SIZE):
        sl = slice(start, start + CLIP_CHUNK_SIZE)
        centre = np.column_stack(
            [0.5 * (xe[ix[sl]] + xe[ix[sl] + 1]), 0.5 * (ye[iy[sl]] + ye[iy[sl] + 1])]
        )
        r = rings[cell[sl]] - centre[:, None, :]
        for axis_idx, half in (
            (0, 0.5 * (xe[ix[sl] + 1] - xe[ix[sl]])),
            (1, 0.5 * (ye[iy[sl] + 1] - ye[iy[sl]])),
        ):
            r = _clip_halfplane(r, axis_idx, half, keep_below=True)
            r = _clip_halfplane(r, axis_idx, -half, keep_below=False)
        nxt = np.roll(r, -1, axis=1)
        shared[sl] = 0.5 * np.abs((r[..., 0] * nxt[..., 1] - nxt[..., 0] * r[..., 1]).sum(axis=1))
    col = np.where(x_desc, x.size - 1 - ix, ix)
    row = np.where(y_desc, y.size - 1 - iy, iy)
    kept = shared > 0.0
    return sparse.csr_array(
        (shared[kept], (cell[kept], row[kept] * x.size + col[kept])),
        shape=(rings.shape[0], y.size * x.size),
    )


def area_mean(weights, stack) -> np.ndarray:
    """Area-weighted mean of ``(k, ny, nx)`` over cells, shape ``(k, n_cells)``; NaN if uncovered.

    Parameters
    ----------
    weights : sparse.csr_array
        Overlap areas in m2, (n_cells, ny * nx), from `model.climate.area_weights`.
    stack : np.ndarray
        Slices (k, ny, nx), NaN without data. Set in `model.climate.on_cells`.

    Returns
    -------
    np.ndarray
        Mean of each slice on each cell.
    """
    flat = np.asarray(stack, dtype=float).reshape(stack.shape[0], -1)
    finite = np.isfinite(flat)
    covered = weights @ finite.T.astype(float)
    total = weights @ np.where(finite, flat, 0.0).T
    mean = np.full(total.shape, np.nan)
    np.divide(total, covered, out=mean, where=covered > 0.0)
    return mean.T


def on_cells(
    stack, x, y, grid: Grid, method: str, idw: InverseDistance = InverseDistance()
) -> np.ndarray:
    """Interpolate ``(k, ny, nx)`` slices onto ``grid`` cells, shape ``(k, n_cells)``.

    Parameters
    ----------
    stack : np.ndarray
        Slices (k, ny, nx), NaN without data. Set in `model.climate.grids_on_cells`.
    x : np.ndarray
        Pixel centres along x, in m. Set in `model.climate.grids_on_cells`.
    y : np.ndarray
        Pixel centres along y, in m. Set in `model.climate.grids_on_cells`.
    grid : Grid
        Mesh of the model.
    method : str
        `nearest`, `linear`, `idw` or `area`.
    idw : InverseDistance, optional
        Numbers of the inverse-distance weighting.

    Returns
    -------
    np.ndarray
        Value of each slice on each cell, (k, n_cells).
    """
    stack = np.asarray(stack, dtype=float)
    if method == "area":
        out = area_mean(area_weights(grid, x, y), stack)
        gap = np.flatnonzero(np.isnan(out).any(axis=0))
        if gap.size:
            sub = Grid(grid.vertices, grid.cells[gap], grid.centres[gap], grid.engine, crs=grid.crs)
            out[:, gap] = np.where(
                np.isnan(out[:, gap]), on_cells(stack, x, y, sub, "nearest"), out[:, gap]
            )
        return out
    pts, centres = _pixels(x, y), grid.centres
    flat = stack.reshape(stack.shape[0], -1)
    out = np.zeros((flat.shape[0], len(centres)))
    last_mask, nearest_idx = None, None
    for i, values in enumerate(flat):
        ok = np.isfinite(values)
        if not ok.any():
            continue
        if method == "nearest":
            if last_mask is None or not np.array_equal(ok, last_mask):
                from scipy.spatial import cKDTree

                nearest_idx, last_mask = cKDTree(pts[ok]).query(centres)[1], ok
            out[i] = values[ok][nearest_idx]
        else:
            out[i] = _interpolate(pts[ok], values[ok], centres, method, idw)
    return out


def grids_on_cells(
    grids,
    time: TimeAxis,
    grid: Grid,
    method: str = "nearest",
    factor: float = 1.0,
    policy: str = "refuse",
    peak_label: str | None = None,
    idw: InverseDistance = InverseDistance(),
    limits: WeatherLimits = WeatherLimits(),
) -> np.ndarray:
    """Project gridded forcing(s) in mm/day onto ``(nper, n_cells)`` rates in m/s (equal weights).

    Parameters
    ----------
    grids : list[Gridded]
        Grids in mm/day, from `model.climate.grids_of`.
    time : TimeAxis
        Stress periods of the run.
    grid : Grid
        Mesh of the model.
    method : str, optional
        `nearest`, `linear`, `idw` or `area`.
    factor : float, optional
        Multiplier of the pixel values.
    policy : str, optional
        `refuse`, `warn` or `ignore` for an uncovered period, as outside_record of `[run]`.
    peak_label : str | None, optional
        Name of the variable for the peak check, None to skip it. Set in
        `model.model._records_or_cells`.
    idw : InverseDistance, optional
        Numbers of the inverse-distance weighting.
    limits : WeatherLimits, optional
        Numbers of `[model.weather_limits]`. From `ModelOptions.weather_limits`.

    Returns
    -------
    np.ndarray
        Rate of each period and cell in m/s, (nper, n_cells), the grids averaged with equal weights.

    Raises
    ------
    DataError
        When a CRS differs, a cell reads no data, the peak exceeds `max_rain`, or a period is
        uncovered.
    """
    unit = to_si(1.0, "mm/day", "velocity")
    total = np.zeros((time.ends.size, grid.n_cells))
    for g in grids:
        refuse_other_crs(g.source, g.crs, grid.crs, "grid")
        pixels = g.values * factor if factor != 1.0 else g.values
        read = (
            pixels[None]
            if g.stamps is None
            else on_periods(time, g.stamps, pixels, policy, f"the grid {g.source}")
        )
        _refuse_nodata(read, g.x, g.y, grid, method, g.source, idw.neighbours)
        if peak_label is not None:
            _, means = spatial_mean(Gridded(g.stamps, g.x, g.y, pixels, g.crs, g.source))
            peak = float(np.nanmax(np.abs(means)))
            if peak > limits.max_rain:
                raise DataError(
                    f"{peak_label} reaches {peak:g} mm/day, beyond any daily rainfall; check unit",
                    code="E209",
                )
        out = on_cells(read, g.x, g.y, grid, method, idw)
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
    policy: str = "refuse",
    idw: InverseDistance = InverseDistance(),
) -> np.ndarray:
    """Interpolate located station records onto ``(nper, n_cells)`` rates in m/s.

    Parameters
    ----------
    records : Sequence[Record]
        Station records with their position (x, y). Set in `model.model._records_or_cells`.
    time : TimeAxis
        Stress periods of the run. From `Given.time`.
    grid : Grid
        Mesh of the model. From `Given.grid`.
    method : str, optional
        `nearest`, `linear` or `idw`. From `Given.options` or set in
        `model.model.climate_on_the_aquifer`.
    factor : float, optional
        Multiplier of the record values.
    policy : str, optional
        `refuse`, `warn` or `ignore` for an uncovered period, as outside_record of `[run]`. From
        `Given.policy`.
    idw : InverseDistance, optional
        Numbers of the inverse-distance weighting. From `Given.options` or set in
        `model.model.climate_on_the_aquifer`.

    Returns
    -------
    np.ndarray
        Rate of each period and cell in m/s, (nper, n_cells).

    Raises
    ------
    ConfigError
        When the method is `area` (E101).
    DataError
        When a station CRS differs, a period is uncovered or a mean is not finite (E209).
    """
    if method == "area":
        raise ConfigError(
            "interpolation_method 'area' requires pixel footprints, not point stations; use nearest, linear or idw",
            code="E101",
        )
    for record in records:
        refuse_other_crs(record.station_id or "?", record.crs, grid.crs, "station")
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
        bad = int(np.flatnonzero(~np.isfinite(means).all(axis=1))[0])
        raise DataError(
            f"station {records[bad].station_id} has non-finite period means, check coverage",
            code="E209",
        )
    units = np.array([to_si(1.0, r.unit, "velocity") for r in records])
    xy = np.array([[r.x, r.y] for r in records], dtype=float)
    return np.array(
        [
            _interpolate(xy, means[:, k] * units, grid.centres, method, idw)
            for k in range(means.shape[1])
        ]
    )


# -- daily basin series ---------------------------------------------------------------------


def basin_series(item: Loaded | None, outline: object | None, unit: str | None = "mm/day"):
    """One daily series of the basin: the mean of the grids over `outline`, else of the stations.

    Station records of a rate are converted to ``unit``; ``unit=None`` keeps the values
    (temperature). Gridded fields are already in mm/day. Returns a ``pandas.Series``
    indexed by day, or None when nothing was loaded.

    Parameters
    ----------
    item : Loaded | None
        Loaded variable, None when not loaded.
    outline : object | None
        Catchment polygon, None to weigh the pixels equally.
    unit : str | None, optional
        Unit to convert station records of a rate to, None to keep their values.

    Returns
    -------
    pd.Series | None
        Series indexed by day, or None.
    """
    import pandas as pd

    if item is None:
        return None
    if item.fields:
        parts = [spatial_mean(g, outline) for g in grids_of(item)]
        stamps = np.concatenate([part[0] for part in parts])
        values = np.concatenate([part[1] for part in parts])
    elif item.records:
        stamps, values = station_mean(item.records)
        if unit is not None:
            values = to_si(values, item.records[0].unit, "velocity") / to_si(1.0, unit, "velocity")
    else:
        return None
    series = pd.Series(values, index=pd.DatetimeIndex(stamps).normalize())
    return series.groupby(level=0).mean()


def on_each_day(series):
    """A series coarser than daily, each sample repeated on the days it stands for.

    A sample of a monthly or yearly record stands for its calendar month or year, another one
    for the usual spacing from its date. A missing sample leaves its days out, as NaN.
    Yearly totals, formulas and the closure count days.

    Parameters
    ----------
    series : pd.Series | None
        Dated series. From `model.climate.basin_series` or `model.climate.gauge_mm_per_day`.

    Returns
    -------
    pd.Series | None
        Daily series, the input unchanged when it is daily or too short.
    """
    import pandas as pd

    if series is None or len(series) < 2:
        return series
    spacing = int(round(np.median(np.diff(series.index.values) / np.timedelta64(1, "D"))))
    if spacing <= 1:
        return series
    periods = series.index.to_period("Y" if spacing >= 365 else "M")
    if spacing >= 28 and periods.is_unique:
        days = pd.date_range(periods[0].start_time, periods[-1].end_time.normalize(), freq="D")
        values = series.set_axis(periods).reindex(days.to_period(periods.freq))
        return pd.Series(values.to_numpy(), index=days)
    last = series.index[-1] + pd.Timedelta(days=spacing - 1)
    days = pd.date_range(series.index[0], last, freq="D")
    return series.reindex(days, method="ffill", limit=spacing - 1)


def gauge_mm_per_day(hydrometry: Loaded | None, area_km2: float | None):
    """The discharge of the outlet gauge as a depth over the catchment, mm/day by day.

    Parameters
    ----------
    hydrometry : Loaded | None
        Loaded discharge with one station, None when not loaded.
    area_km2 : float | None
        Catchment area, in km2.

    Returns
    -------
    pd.Series
        Discharge by day, in mm/day.

    Raises
    ------
    DataError
        When no gauge or several are loaded, or the area is unknown (E206).
    """
    if hydrometry is None or not hydrometry.records:
        raise DataError("no [data.discharge] loaded, add it", code="E206")
    if len(hydrometry.records) != 1:
        raise DataError(
            f"{len(hydrometry.records)} gauges loaded, keep the one at the outlet", code="E206"
        )
    if not area_km2 or area_km2 <= 0:
        raise DataError("the catchment area is unknown, delineate the catchment", code="E206")
    import pandas as pd

    record = hydrometry.records[0]
    discharge = to_si(np.asarray(record.values, dtype=float), record.unit, "discharge")
    series = pd.Series(discharge, index=pd.DatetimeIndex(record.stamps).normalize())
    # m3/s over km2 to mm/day: * 86400 s * 1000 mm / 1e6 m2
    return series.groupby(level=0).mean() * 86400.0 * 1000.0 / (area_km2 * 1e6)


# -- scenarios and volume closure -----------------------------------------------------------


def scenario(values, stamps, dry_years=(), repeat: int = 0, start: int | None = None) -> np.ndarray:
    """Replace each sample with the mean of its calendar month.

    Dry years are inserted, `repeat` of them from `start`.

    Parameters
    ----------
    values : np.ndarray
        Samples of the record, first axis being time.
    stamps : np.ndarray
        Date of each sample.
    dry_years : Sequence[int], optional
        Years whose monthly means make the dry year.
    repeat : int, optional
        Number of dry years inserted.
    start : int | None, optional
        Calendar year of the first dry year.

    Returns
    -------
    np.ndarray
        Scenario values, with the shape of `values`.

    Raises
    ------
    DataError
        When the record lacks a month or a dry year, or `start` is outside it (E209).
    """
    stamps = np.asarray(stamps, dtype="datetime64[s]")
    month = stamps.astype("datetime64[M]").astype(int) % 12
    year = stamps.astype("datetime64[Y]").astype(int) + 1970
    values = np.asarray(values, dtype=float)
    if np.unique(month).size < 12:
        raise DataError(
            f"[data.recharge.scenario] covers only {np.unique(month).size} months; load a full year",
            code="E209",
        )
    out = np.stack([values[month == m].mean(axis=0) for m in range(12)])[month]
    if dry_years:
        in_dry = np.isin(year, dry_years)
        missing = sorted(set(dry_years) - set(year[in_dry]))
        if missing:
            raise DataError(
                f"[data.recharge.scenario] dry_years {missing} are not covered by the record",
                code="E209",
            )
        dry = np.stack([values[in_dry & (month == m)].mean(axis=0) for m in range(12)])
        row = (year >= start) & (year < start + repeat)
        if not row.any():
            raise DataError(
                f"[data.recharge.scenario] dry-year start {start} lies outside {year.min()}-{year.max()}",
                code="E209",
            )
        out[row] = dry[month[row]]
    return out


def scenario_of(item: Loaded, options) -> Loaded:
    """The loaded recharge replaced by its scenario, stations and grids alike.

    `options` is `[data.recharge.scenario]`.

    Parameters
    ----------
    item : Loaded
        Loaded recharge. Set in `pipeline.data.data_of`.
    options : object
        Table `[data.recharge.scenario]`.

    Returns
    -------
    Loaded
        Recharge with its stations and grids replaced.
    """
    years = {"dry_years": options.dry_years, "repeat": options.repeat, "start": options.start}
    fields = []
    for dataset in item.fields:
        out = dataset.copy()
        for name, variable in dataset.data_vars.items():
            if "time" in variable.dims:
                first = variable.transpose("time", ...)
                values = scenario(first.values, dataset["time"].values, **years)
                out[name] = first.copy(data=values)
        fields.append(out)
    records = [
        replace(r, values=scenario(r.values, r.stamps, **years), source=f"{r.source} scenario")
        for r in item.records
    ]
    return replace(item, records=tuple(records), fields=tuple(fields))


def closure_station(discharge: Loaded | None, station: str, gauge_id: str | None) -> Loaded | None:
    """The discharge record the volume is closed on.

    "gauge" is the only record loaded, else the one of [site] gauge.

    Parameters
    ----------
    discharge : Loaded | None
        Loaded discharge, None when not loaded. Set in `model.climate.volume_closure`.
    station : str
        `"gauge"` or a station id, from `[data]` closure.
    gauge_id : str | None
        Station of `[site]` gauge, None when not written.

    Returns
    -------
    Loaded | None
        Discharge with the chosen record only, or unchanged when nothing has to be chosen.

    Raises
    ------
    DataError
        When the station is not among the loaded ones (E204).
    """
    records = () if discharge is None else discharge.records
    if not records or (station == "gauge" and len(records) == 1):
        return discharge
    name = gauge_id if station == "gauge" else station
    found = tuple(r for r in records if r.station_id == name)
    if len(found) != 1:
        loaded = ", ".join(str(r.station_id) for r in records)
        raise DataError(
            f"[data] closure finds no station {name!r} in [data] discharge (loaded: {loaded}), "
            "write closure = one of them",
            code="E204",
        )
    return replace(discharge, records=found)


def closure_days(first, last, gauge, recharge, runoff=None) -> tuple[np.ndarray, np.ndarray]:
    """Gauge and water out of the soil (recharge + runoff), mm/day, on their common days.

    Each series is a ``(stamps, values)`` pair. Days ``first`` to ``last`` are both
    included, and a runoff that is not given counts as zero.

    Parameters
    ----------
    first : date
        First day, included.
    last : date
        Last day, included.
    gauge : tuple
        Gauge as (stamps, values) in mm/day.
    recharge : tuple
        Recharge as (stamps, values) in mm/day.
    runoff : tuple | None, optional
        Runoff as (stamps, values) in mm/day, None for zero.

    Returns
    -------
    gauge : np.ndarray
        Gauge values on the common days.
    water : np.ndarray
        Recharge plus runoff on the common days.
    """
    days = np.arange(np.datetime64(first, "D"), np.datetime64(last, "D") + np.timedelta64(1, "D"))
    g, r = _on_days(days, gauge), _on_days(days, recharge)
    q = np.zeros(days.size) if runoff is None else _on_days(days, runoff)
    ok = np.isfinite(g) & np.isfinite(r) & np.isfinite(q)
    return g[ok], r[ok] + q[ok]


def closure_factor(first, last, gauge, recharge, runoff=None, *, min_days: int) -> float:
    """Compute the volume closure ratio of the gauge.

    The ratio is F = mean(gauge) / mean(recharge + runoff) on the common finite days, in mm/day. It
    is refused under `min_days` common days.

    It is refused under `min_days` common days.

    Parameters
    ----------
    first : date
        First day, included.
    last : date
        Last day, included.
    gauge : tuple
        Gauge as (stamps, values) in mm/day.
    recharge : tuple
        Recharge as (stamps, values) in mm/day.
    runoff : tuple | None, optional
        Runoff as (stamps, values) in mm/day, None for zero.
    min_days : int
        Fewest common days accepted.

    Returns
    -------
    float
        Factor F, dimensionless.

    Raises
    ------
    DataError
        When the common days are too few (E206) or a mean is not positive (E209).
    """
    g, water = closure_days(first, last, gauge, recharge, runoff)
    if g.size < min_days:
        raise DataError(
            f"[data] closure needs {min_days} common finite days, found {g.size}; "
            "widen the window or write factor = <number>",
            code="E206",
        )
    gauge_mean, forcing_mean = float(g.mean()), float(water.mean())
    factor = gauge_mean / forcing_mean if forcing_mean > 0.0 else float("nan")
    if not (np.isfinite(factor) and factor > 0.0):
        raise DataError(
            f"[data] closure requires positive gauge ({gauge_mean:.3g}) and forcing "
            f"({forcing_mean:.3g}) means; check the units of the series",
            code="E209",
        )
    return factor


@dataclass(frozen=True)
class VolumeClosure:
    """The factor F on recharge and runoff, its origin, and what a computed F rests on.

    Parameters
    ----------
    factor : float
        Factor F on recharge and runoff.
    origin : str
        `written` by hand, or computed against the `gauge`.
    station : str | None, optional
        Id of the gauge, None for a written factor.
    start : date | None, optional
        First day of the window, None for a written factor.
    end : date | None, optional
        Last day of the window, None for a written factor.
    n_days : int | None, optional
        Number of common days, None for a written factor.
    gauge_mm_per_year : float | None, optional
        Mean gauge discharge, in mm per year, None for a written factor.
    forcing_mm_per_year : float | None, optional
        Mean recharge plus runoff, in mm per year, None for a written factor.
    """

    factor: float
    origin: str  # "written" by hand, or computed against the "gauge"
    station: str | None = None
    start: date | None = None
    end: date | None = None
    n_days: int | None = None
    gauge_mm_per_year: float | None = None
    forcing_mm_per_year: float | None = None

    def warning(self) -> str:
        """The one line that says the forcing was corrected.

        Returns
        -------
        str
            Warning text.
        """
        head = f"volume closure on: recharge and runoff multiplied by F = {self.factor:g}, "
        if self.origin == "written":
            return head + "written by hand in [data] closure"
        return (
            f"{head}computed against {self.station} over {self.start} to {self.end} "
            f"({self.n_days} days); PBIAS and KGE beta on this window are not independent"
        )


def volume_closure(
    options: ClosureOptions,
    loaded: dict[str, Loaded],
    area_km2: float | None,
    run_window: tuple[date, date] | None,
    outline: object | None = None,
    gauge_id: str | None = None,
) -> VolumeClosure:
    """F of ``[data] closure``: the written one, or the one that closes the volume.

    A computed F reads the days of `options`, each missing bound taken from the run, else from
    the gauge record. `gauge_id` is [site] gauge.

    Parameters
    ----------
    options : ClosureOptions
        Closure of `[data]`.
    loaded : dict[str, Loaded]
        Loaded data by variable. Set in `pipeline.data.data_of`.
    area_km2 : float | None
        Catchment area in km2, None when unknown. From `pipeline.data.area_of`.
    run_window : tuple[date, date] | None
        Start and end of the run, None to take those of the gauge record. Set in
        `pipeline.data.data_of`.
    outline : object | None, optional
        Catchment polygon, None to weigh the pixels equally. Set in `pipeline.data.data_of`.
    gauge_id : str | None, optional
        Station of `[site]` gauge, None when not written.

    Returns
    -------
    VolumeClosure
        Factor and what it rests on.

    Raises
    ------
    ConfigError
        When no recharge is loaded (E102).
    DataError
        When a series is missing, too short or not positive.
    """
    if "recharge" not in loaded:
        raise ConfigError(
            "[data] closure scales the loaded recharge and none was loaded: write [data] recharge",
            code="E102",
        )
    if options.factor is not None:
        return VolumeClosure(float(options.factor), "written")
    recharge = on_each_day(basin_series(loaded["recharge"], outline))
    if recharge is None:
        raise DataError(
            "[data] closure reads a recharge series and [data] recharge loaded none, write a factor",
            code="E206",
        )
    station = closure_station(loaded.get("discharge"), options.station, gauge_id)
    gauge = on_each_day(gauge_mm_per_day(station, area_km2))
    runoff = on_each_day(basin_series(loaded.get("runoff"), outline))
    first, last = run_window or (gauge.index[0].date(), gauge.index[-1].date())
    first, last = options.start or first, options.end or last
    series = [None if s is None else (s.index.values, s.values) for s in (gauge, recharge, runoff)]
    factor = closure_factor(first, last, *series, min_days=options.fewest_days)
    g, water = closure_days(first, last, *series)
    return VolumeClosure(
        factor,
        "gauge",
        station.records[0].station_id,
        first,
        last,
        int(g.size),
        float(g.mean()) * DAYS_PER_YEAR,
        float(water.mean()) * DAYS_PER_YEAR,
    )


def scaled(item: Loaded, factor: float, reason: str = "volume closure") -> Loaded:
    """The loaded variable times ``factor``: stations, grids and rasters, sources marked.

    Parameters
    ----------
    item : Loaded
        Loaded variable. Set in `pipeline.data.data_of`.
    factor : float
        Multiplier, dimensionless.
    reason : str, optional
        Text added to the sources.

    Returns
    -------
    Loaded
        Copy of the item with scaled values.
    """
    mark = f" x {factor:g} ({reason})"
    fields = []
    for dataset in item.fields:
        out = dataset.copy()
        for name, variable in dataset.data_vars.items():
            if variable.ndim >= 2:  # a scalar grid_mapping variable is no flux
                out[name] = variable.copy(data=variable.values * factor)
        fields.append(out)
    rasters = []
    for raster in item.rasters:
        values = np.asarray(raster.values, dtype=float)
        empty = np.isnan(values) if raster.nodata is None else values == raster.nodata
        rasters.append(replace(raster, values=np.where(empty, values, values * factor)))
    return replace(
        item,
        records=tuple(
            replace(r, values=np.asarray(r.values, dtype=float) * factor, source=r.source + mark)
            for r in item.records
        ),
        fields=tuple(fields),
        rasters=tuple(rasters),
    )


# -- geometry and validation internals ------------------------------------------------------


def _pixels(x, y) -> np.ndarray:
    """``(ny * nx, 2)`` pixel centres of a regular grid, row-major, in model CRS metres.

    Parameters
    ----------
    x : np.ndarray
        Pixel centres along x, in m. Set in `model.climate.grids_on_cells`.
    y : np.ndarray
        Pixel centres along y, in m. Set in `model.climate.grids_on_cells`.

    Returns
    -------
    np.ndarray
        Centres (ny * nx, 2), row-major.
    """
    px, py = np.meshgrid(np.asarray(x, dtype=float), np.asarray(y, dtype=float), indexing="xy")
    return np.column_stack([px.ravel(), py.ravel()])


def _idw(points, values, targets, idw: InverseDistance) -> np.ndarray:
    """Inverse-distance weighting of ``values`` at ``targets`` over the nearest neighbours.

    Parameters
    ----------
    points : np.ndarray
        Sample positions (n, 2), in m. From `model.climate._pixels` or set in
        `model.climate.stations_on_cells`.
    values : np.ndarray
        Sample values, (n,). Set in `model.climate.on_cells` or `model.climate.stations_on_cells`.
    targets : np.ndarray
        Positions to fill (m, 2), in m. From `Grid.centres`.
    idw : InverseDistance
        Numbers of the inverse-distance weighting.

    Returns
    -------
    np.ndarray
        Value at each target.
    """
    from scipy.spatial import cKDTree

    k = min(len(points), idw.neighbours)
    distances, indices = cKDTree(points).query(targets, k=k)
    if k == 1:
        distances, indices = distances.reshape(-1, 1), indices.reshape(-1, 1)
    weights = np.zeros_like(distances, dtype=float)
    np.divide(1.0, np.power(distances, idw.power), out=weights, where=distances > 0)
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


def _interpolate(points, values, targets, method: str, idw: InverseDistance) -> np.ndarray:
    """``nearest``, ``linear`` or ``idw`` interpolation; outside the hull, the nearest sample.

    Parameters
    ----------
    points : np.ndarray
        Sample positions (n, 2), in m. From `model.climate._pixels` or set in
        `model.climate.stations_on_cells`.
    values : np.ndarray
        Sample values, (n,). Set in `model.climate.on_cells` or `model.climate.stations_on_cells`.
    targets : np.ndarray
        Positions to fill (m, 2), in m. From `Grid.centres`.
    method : str
        `nearest`, `linear` or `idw`.
    idw : InverseDistance
        Numbers of the inverse-distance weighting.

    Returns
    -------
    np.ndarray
        Value at each target, NaN replaced by zero.
    """
    if method == "idw":
        return _idw(points, values, targets, idw)
    from scipy.interpolate import griddata

    out = np.asarray(griddata(points, values, (targets[:, 0], targets[:, 1]), method=method))
    if method != "nearest" and np.isnan(out).any():
        # Fill points outside the convex hull of linear triangulation with nearest neighbour.
        near = griddata(points, values, (targets[:, 0], targets[:, 1]), method="nearest")
        out = np.where(np.isnan(out), near, out)
    return np.nan_to_num(out, nan=0.0)


def _pixel_edges(centres, axis: str) -> tuple[np.ndarray, bool]:
    """Pixel boundary coordinates along one regular axis (metres) and whether it descends.

    Parameters
    ----------
    centres : np.ndarray
        Sorted pixel centres along one axis, in m. Set in `model.climate.area_weights`.
    axis : str
        Name of the axis, for the refusal.

    Returns
    -------
    edges : np.ndarray
        Ascending pixel edges, in m.
    descending : bool
        True when the centres descend.

    Raises
    ------
    DataError
        When there are fewer than two centres or they are not sorted (E209).
    """
    c = np.asarray(centres, dtype=float).reshape(-1)
    if c.size < 2:
        raise DataError(
            f"interpolation_method 'area' needs at least two pixel centres along {axis}",
            code="E209",
        )
    step = np.diff(c)
    descending = bool(np.all(step < 0))
    if not (descending or np.all(step > 0)):
        raise DataError(f"pixel centres along {axis} are not sorted, sort the axis", code="E209")
    c = c[::-1] if descending else c
    mid = 0.5 * (c[:-1] + c[1:])
    return np.concatenate([[2.0 * c[0] - mid[0]], mid, [2.0 * c[-1] - mid[-1]]]), descending


def _clip_halfplane(
    rings: np.ndarray, axis: int, bound: np.ndarray, keep_below: bool
) -> np.ndarray:
    """Sutherland-Hodgman clip of ``(n, m, 2)`` polygon rings by one axis-aligned half-plane.

    Parameters
    ----------
    rings : np.ndarray
        Polygon rings (n, m, 2). Set in `model.climate.area_weights`.
    axis : int
        0 for x, 1 for y. Set in `model.climate.area_weights`.
    bound : np.ndarray
        Position of the line that bounds the half-plane, (n,). Set in `model.climate.area_weights`.
    keep_below : bool
        True to keep the side at or below `bound`.

    Returns
    -------
    np.ndarray
        Clipped rings, padded with their last point.
    """
    n, m = rings.shape[:2]
    value = rings[..., axis]
    inside = value <= bound[:, None] if keep_below else value >= bound[:, None]
    nxt = np.roll(rings, -1, axis=1)
    nxt_inside = np.roll(inside, -1, axis=1)
    step = nxt[..., axis] - value
    t = np.divide(bound[:, None] - value, step, out=np.zeros_like(value), where=step != 0.0)
    crossing = rings + t[..., None] * (nxt - rings)
    slots = np.stack([crossing, nxt], axis=2).reshape(n, 2 * m, 2)
    valid = np.stack([inside != nxt_inside, nxt_inside], axis=2).reshape(n, 2 * m)
    pos = np.cumsum(valid, axis=1) - 1
    count = pos[:, -1] + 1
    width = max(int(count.max(initial=0)), 1)
    out = np.zeros((n, width, 2))
    row, col = np.nonzero(valid)
    out[row, pos[row, col]] = slots[row, col]
    last = out[np.arange(n), np.maximum(count - 1, 0)]
    return np.where((np.arange(width)[None, :] >= count[:, None])[..., None], last[:, None, :], out)


def _same_crs(left, right) -> bool:
    """True when two CRS strings name the same CRS, axis order ignored.

    Parameters
    ----------
    left : str
        First CRS.
    right : str
        Second CRS. From `Grid.crs` or `Site.crs`.

    Returns
    -------
    bool
        True also when a string cannot be read as a CRS.
    """
    from pyproj import CRS
    from pyproj.exceptions import CRSError

    if str(left).strip().upper() == str(right).strip().upper():
        return True
    try:
        a, b = CRS.from_user_input(str(left)), CRS.from_user_input(str(right))
    except CRSError:
        return True
    return a.equals(b, ignore_axis_order=True) or (
        a.to_epsg() is not None and a.to_epsg() == b.to_epsg()
    )


def refuse_other_crs(name: str, found, crs: str | None, what: str) -> None:
    """Refuse a forcing whose CRS is not the one of the model, `crs`.

    Parameters
    ----------
    name : str
        Name of the forcing.
    found : str | None
        CRS of the forcing, None when unknown.
    crs : str | None
        CRS of the mesh. From `Grid.crs` or `Site.crs`.
    what : str
        Kind of the forcing, `grid` or `station`.

    Raises
    ------
    DataError
        When both CRS are known and differ (E209).
    """
    if found and crs and not _same_crs(found, crs):
        raise DataError(
            f"{what} {name} is in {found} while the mesh is in {crs}; reproject to {crs}",
            code="E209",
        )


def _refuse_nodata(stack, x, y, grid: Grid, method: str, name: str, neighbours: int) -> None:
    """Refuse nodata pixels that the chosen ``method`` would read under a mesh cell.

    Parameters
    ----------
    stack : np.ndarray
        Slices (k, ny, nx), NaN without data. Set in `model.climate.grids_on_cells`.
    x : np.ndarray
        Pixel centres along x, in m. Set in `model.climate.grids_on_cells`.
    y : np.ndarray
        Pixel centres along y, in m. Set in `model.climate.grids_on_cells`.
    grid : Grid
        Mesh of the model.
    method : str
        `nearest`, `linear`, `idw` or `area`.
    name : str
        Name of the grid in messages. Set in `model.climate.grids_on_cells`.
    neighbours : int
        Pixels a cell reads with `idw`. From `InverseDistance.neighbours`.

    Raises
    ------
    DataError
        When a cell would read a pixel without data (E209).
    """
    nodata = ~np.isfinite(stack.reshape(stack.shape[0], -1))
    if method == "linear" and min(len(x), len(y)) < 2:
        raise DataError(
            f"gridded forcing {name} ({len(y)}x{len(x)}) is too small for 'linear'; use nearest, idw or area",
            code="E209",
        )
    if not nodata.any():
        return
    if nodata.all(axis=1).any():
        raise DataError(f"gridded forcing {name} has no valid pixel in a slice", code="E209")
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
        k = min(len(pts), neighbours)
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
            f"gridded forcing {name} has nodata under {int(hit.any(axis=1).sum())} cell(s), "
            f"first cell {int(np.flatnonzero(hit.any(axis=1))[0])}; cover the domain",
            code="E209",
        )


def _on_days(days: np.ndarray, series) -> np.ndarray:
    """Sample a dated ``(stamps, values)`` series on each day of ``days`` (NaN where absent).

    Parameters
    ----------
    days : np.ndarray
        Days to sample, datetime64. Set in `model.climate.closure_days`.
    series : tuple
        Dated series as (stamps, values), stamps sorted.

    Returns
    -------
    np.ndarray
        Value on each day, NaN where absent.
    """
    out = np.full(days.size, np.nan)
    stamps = np.asarray(series[0], dtype="datetime64[D]")
    at = np.clip(np.searchsorted(stamps, days), 0, stamps.size - 1)
    hit = stamps[at] == days
    out[hit] = np.asarray(series[1], dtype=float)[at[hit]]
    return out
