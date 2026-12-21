"""The lake bed carved into the column: regrid, abacus reconciliation, re-grade, carve.

The bathymetry raster is resampled onto the lake cells by zonal mean (pixel centres
inside the cell polygon), with a bilinear sample at the vertex mean when too few pixels
qualify, then reconciled to the abacus by area-weighted quantile mapping, so the carved
bed reproduces the stage-area curve of [data.lakes.lake_abacus]. The carve re-grades
each lake column around the bed: fixed-area puts the bed at the bottom of the deepest
occupied layer, marnage keeps the cell active with its top on the bed. The carved bed is
what the MF6 LAK package reads as `belev` of the VERTICAL connections and the bank band
of the HORIZONTAL ones (Langevin et al. 2017, mf6io.pdf, LAK CONNECTIONDATA).
"""

from __future__ import annotations

import dataclasses
import warnings
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

import numpy as np

from hydromodpy.errors import ConfigError
from hydromodpy.grid import Grid, geometry
from hydromodpy.model.column import Column
from hydromodpy.model.lakes import LakeOptions
from hydromodpy.terrain.dem import Raster

AREA_SCALE_WARN_TOLERANCE = 0.05
"""Departure of the mesh footprint area from the abacus full-pool area, in share, that
warns: beyond it the reconciled bed is stretched onto a footprint that does not match
the hypsometry, so every carved bed elevation shifts."""


@dataclass(frozen=True)
class LakeBed:
    """The bed carved into the columns of one lake. `bed_by_cell` is the carved bed (after
    the min_thickness clamp), in m; `occupied_by_cell` is empty for a marnage lake."""

    bed_by_cell: dict[int, float]
    area_by_cell: dict[int, float]
    occupied_layers: int
    occupied_by_cell: dict[int, int]
    marnage: bool
    abacus_stage: list[float] | None
    abacus_sarea: list[float] | None
    abacus_volume: list[float] | None
    sim_volume: list[float] | None
    sim_sarea: list[float] | None
    diagnostics: dict[str, float]


def _raster_frame(raster: Raster) -> tuple[np.ndarray, float, float, float, float, int, int]:
    """The raster as (values with NaN nodata, xmin, ymax, dx, dy, nrows, ncols)."""
    values = np.asarray(raster.values, dtype=float)
    if raster.nodata is not None:
        values = np.where(values == float(raster.nodata), np.nan, values)
    a, _, c, _, e, f = raster.transform
    nrows, ncols = values.shape
    return values, float(c), float(f), abs(float(a)), abs(float(e)), int(nrows), int(ncols)


def _sample(frame: tuple, x: float, y: float) -> float:
    """Bilinear sample at (x, y), NaN outside the raster support."""
    values, xmin, ymax, dx, dy, nrows, ncols = frame
    if dx <= 0.0 or dy <= 0.0 or nrows < 1 or ncols < 1:
        return float("nan")
    xmax = xmin + ncols * dx
    ymin = ymax - nrows * dy
    if not (xmin <= x <= xmax and ymin <= y <= ymax):
        return float("nan")
    col_float = (x - xmin) / dx - 0.5
    row_float = (ymax - y) / dy - 0.5
    col0 = int(np.floor(col_float))
    row0 = int(np.floor(row_float))
    wc = col_float - np.floor(col_float)
    wr = row_float - np.floor(row_float)
    corners = (
        (np.clip(row0, 0, nrows - 1), np.clip(col0, 0, ncols - 1), (1.0 - wr) * (1.0 - wc)),
        (np.clip(row0, 0, nrows - 1), np.clip(col0 + 1, 0, ncols - 1), (1.0 - wr) * wc),
        (np.clip(row0 + 1, 0, nrows - 1), np.clip(col0, 0, ncols - 1), wr * (1.0 - wc)),
        (np.clip(row0 + 1, 0, nrows - 1), np.clip(col0 + 1, 0, ncols - 1), wr * wc),
    )
    numerator = 0.0
    denominator = 0.0
    for row, col, weight in corners:
        value = values[row, col]
        if np.isfinite(value):
            numerator += value * weight
            denominator += weight
    return numerator / denominator if denominator > 0.0 else float("nan")


def _zonal_mean(
    *,
    poly: np.ndarray,
    frame: tuple,
    min_pixels: int,
) -> float | None:
    """Mean of the pixel centres inside `poly`; None when fewer than min_pixels."""
    import shapely

    values, xmin, ymax, dx, dy, nrows, ncols = frame
    px_min, py_min = float(poly[:, 0].min()), float(poly[:, 1].min())
    px_max, py_max = float(poly[:, 0].max()), float(poly[:, 1].max())
    col_lo = max(int(np.floor((px_min - xmin) / dx)), 0)
    col_hi = min(int(np.ceil((px_max - xmin) / dx)), ncols - 1)
    row_lo = max(int(np.floor((ymax - py_max) / dy)), 0)
    row_hi = min(int(np.ceil((ymax - py_min) / dy)), nrows - 1)
    if col_hi < col_lo or row_hi < row_lo:
        return None
    cols = np.arange(col_lo, col_hi + 1)
    rows = np.arange(row_lo, row_hi + 1)
    cx = xmin + (cols + 0.5) * dx
    cy = ymax - (rows + 0.5) * dy
    gx, gy = np.meshgrid(cx, cy)
    block = values[row_lo : row_hi + 1, col_lo : col_hi + 1]
    keep = shapely.contains_xy(shapely.Polygon(poly), gx, gy) & np.isfinite(block)
    if int(np.count_nonzero(keep)) < max(1, int(min_pixels)):
        return None
    return float(np.mean(block[keep]))


def cell_bed_from_surface(
    grid: Grid,
    raster: Raster,
    cell_ids: Sequence[int],
    *,
    min_pixels: int = 1,
) -> dict[int, float]:
    """The bed of each cell: the zonal mean, else a bilinear sample at the vertex mean."""
    frame = _raster_frame(raster)
    geo = geometry(grid)
    out: dict[int, float] = {}
    for cid in cell_ids:
        row = geo.padded[int(cid)]
        poly = np.asarray(grid.vertices, dtype=float)[row[row >= 0]]
        bed = _zonal_mean(poly=poly, frame=frame, min_pixels=min_pixels)
        if bed is None or not np.isfinite(bed):
            bed = _sample(frame, float(poly[:, 0].mean()), float(poly[:, 1].mean()))
        out[int(cid)] = float(bed)
    return out


def _checked_abacus(
    abacus_stage: Sequence[float], abacus_sarea: Sequence[float]
) -> tuple[np.ndarray, np.ndarray]:
    """The abacus columns as arrays, or refuse one the remap cannot invert."""
    stage = np.asarray(abacus_stage, dtype=float)
    sarea = np.asarray(abacus_sarea, dtype=float)
    if stage.size < 2 or stage.size != sarea.size:
        raise ConfigError(
            "reconcile_bed_to_abacus: abacus needs >= 2 aligned stage/sarea rows", code="E101"
        )
    if np.any(np.diff(stage) <= 0.0):
        raise ConfigError(
            "reconcile_bed_to_abacus: abacus stage must be strictly increasing", code="E101"
        )
    if np.any(np.diff(sarea) < -1e-9):
        raise ConfigError(
            "reconcile_bed_to_abacus: abacus sarea must be non-decreasing", code="E101"
        )
    if sarea[-1] <= 0.0:
        raise ConfigError("reconcile_bed_to_abacus: abacus top sarea must be positive", code="E101")
    return stage, sarea


def _beds_with_gaps_at_the_median(beds: np.ndarray) -> tuple[np.ndarray, int]:
    """Put a NaN bed at the median; return the beds and the count filled."""
    finite = np.isfinite(beds)
    if not np.any(finite):
        raise ConfigError("reconcile_bed_to_abacus: no finite regridded bed to rank", code="E101")
    if not np.all(finite):
        beds = beds.copy()
        beds[~finite] = float(np.median(beds[finite]))
    return beds, int(np.count_nonzero(~finite))


def _sarea_inverse(stage: np.ndarray, sarea: np.ndarray, target_area: float) -> float:
    """Smallest stage whose wetted area reaches `target_area`."""
    if target_area <= sarea[0]:
        return float(stage[0])
    for i in range(sarea.size - 1):
        s0 = sarea[i]
        s1 = sarea[i + 1]
        if s1 <= target_area:
            continue
        if s0 >= target_area:
            return float(stage[i])
        frac = (target_area - s0) / (s1 - s0)
        return float(stage[i] + frac * (stage[i + 1] - stage[i]))
    return float(stage[-1])


def _quantile_mapped(
    beds: np.ndarray, areas: np.ndarray, stage: np.ndarray, sarea: np.ndarray, scale: float
) -> np.ndarray:
    """Give each cell the abacus stage at its ranked mid area."""
    order = np.argsort(beds, kind="stable")
    areas_sorted = areas[order]
    cum = np.cumsum(areas_sorted)
    cum_mid = cum - 0.5 * areas_sorted
    carved_sorted = np.array(
        [_sarea_inverse(stage, sarea, a_mid / scale) for a_mid in cum_mid], dtype=float
    )
    carved = np.empty_like(carved_sorted)
    carved[order] = carved_sorted
    return carved


def reconcile_bed_to_abacus(
    *,
    bed_by_cell: Mapping[int, float],
    area_by_cell: Mapping[int, float],
    abacus_stage: Sequence[float],
    abacus_sarea: Sequence[float],
) -> tuple[dict[int, float], dict[str, float]]:
    """Re-map the regridded bed to the abacus area-elevation distribution.

    Each cell is ranked by its regridded bed and given the abacus stage at the mid area
    of its rank, scaled by footprint area over full-pool area, so the flooded area of
    the carved bed follows the abacus sarea at every stage.
    """
    cells = sorted(int(c) for c in bed_by_cell)
    if not cells:
        raise ConfigError("reconcile_bed_to_abacus: no lake cells", code="E101")
    stage, sarea = _checked_abacus(abacus_stage, abacus_sarea)
    beds = np.array([bed_by_cell[c] for c in cells], dtype=float)
    areas = np.array([float(area_by_cell[c]) for c in cells], dtype=float)
    if np.any(areas <= 0.0):
        raise ConfigError("reconcile_bed_to_abacus: cell areas must be positive", code="E101")
    beds, n_filled = _beds_with_gaps_at_the_median(beds)
    footprint_area = float(np.sum(areas))
    abacus_area_max = float(sarea[-1])
    scale = footprint_area / abacus_area_max
    if abs(scale - 1.0) > AREA_SCALE_WARN_TOLERANCE:
        warnings.warn(
            f"reconcile_bed_to_abacus: mesh footprint area {footprint_area:.0f} m2 departs from "
            f"the abacus full-pool area {abacus_area_max:.0f} m2 by {abs(scale - 1.0) * 100:.1f}%; "
            "the carved bed is stretched onto the footprint, so check the lake polygon and the "
            "mesh boundary.",
            RuntimeWarning,
            stacklevel=2,
        )
    carved = _quantile_mapped(beds, areas, stage, sarea, scale)
    bed_out = {cells[i]: float(carved[i]) for i in range(len(cells))}
    diagnostics = {
        "footprint_area": footprint_area,
        "abacus_area_max": abacus_area_max,
        "area_scale": scale,
        "n_cells": float(len(cells)),
        "n_bed_filled": float(n_filled),
        "carved_bed_min": float(np.min(carved)),
        "carved_bed_max": float(np.max(carved)),
    }
    return bed_out, diagnostics


def reconstruct_lake_bed(
    grid: Grid,
    raster: Raster,
    cell_ids: Sequence[int],
    area_by_cell: Mapping[int, float],
    *,
    abacus_stage: Sequence[float],
    abacus_sarea: Sequence[float],
    reconcile: bool = True,
    min_pixels: int = 1,
) -> tuple[dict[int, float], dict[str, float]]:
    """Regrid the bathymetry onto the lake cells, reconciled to the abacus."""
    raw_bed = cell_bed_from_surface(grid, raster, cell_ids, min_pixels=min_pixels)
    if not reconcile:
        return raw_bed, {"n_cells": float(len(raw_bed)), "area_scale": 1.0}
    return reconcile_bed_to_abacus(
        bed_by_cell=raw_bed,
        area_by_cell=area_by_cell,
        abacus_stage=abacus_stage,
        abacus_sarea=abacus_sarea,
    )


def simulate_abacus(
    *,
    bed_by_cell: Mapping[int, float],
    area_by_cell: Mapping[int, float],
    stages: Sequence[float],
) -> dict[str, np.ndarray]:
    """The stage, volume and sarea the per-cell bed floods at each stage."""
    cells = sorted(int(c) for c in bed_by_cell)
    if not cells:
        raise ConfigError("simulate_abacus: no lake cells", code="E101")
    bed = np.array([float(bed_by_cell[c]) for c in cells], dtype=float)
    area = np.array([float(area_by_cell[c]) for c in cells], dtype=float)
    stage = np.asarray(stages, dtype=float)
    depth = stage[:, None] - bed[None, :]
    wet = depth > 0.0
    volume = np.sum(np.where(wet, depth, 0.0) * area[None, :], axis=1)
    sarea = np.sum(np.where(wet, area[None, :], 0.0), axis=1)
    return {"stage": stage, "volume": volume, "sarea": sarea}


def _bed_ceiling(terrain_ceiling: float, stage_max: float | None) -> float:
    """Highest bed a column may carry: the terrain, or the full pool when higher."""
    if stage_max is None:
        return terrain_ceiling
    return max(terrain_ceiling, float(stage_max))


def _regrade_segment(
    *,
    orig_top: float,
    orig_bottoms: np.ndarray,
    top_edge: float,
    bot_edge: float,
    min_thickness: float,
) -> np.ndarray:
    """Re-proportion layer bottoms into [bot_edge, top_edge], each at least min_thickness."""
    orig_bottoms = np.asarray(orig_bottoms, dtype=float)
    count = orig_bottoms.size
    tops = np.concatenate(([orig_top], orig_bottoms[:-1]))
    thick = tops - orig_bottoms
    total = float(np.sum(thick))
    frac = np.full(count, 1.0 / count) if total <= 0.0 else thick / total
    new_total = float(top_edge) - float(bot_edge)
    floor = max(float(min_thickness), 0.0)
    surplus = new_total - count * floor
    if surplus > 0.0:
        new_thick = floor + frac * surplus
    else:
        new_thick = np.full(count, new_total / count)
    new_bottoms = top_edge - np.cumsum(new_thick)
    new_bottoms[-1] = bot_edge
    return new_bottoms


def regrade_column_to_bed(
    *,
    top: float,
    botm_col: np.ndarray,
    bed: float,
    occupied_layers: int,
    min_thickness: float,
    stage_max: float | None = None,
) -> np.ndarray:
    """New bottoms of one column, the bed at `botm[occupied_layers - 1]`; top unchanged."""
    botm_col = np.asarray(botm_col, dtype=float)
    nlay = botm_col.size
    occ = int(occupied_layers)
    if occ < 1 or occ >= nlay:
        raise ConfigError(
            f"regrade_column_to_bed: occupied_layers={occ} must satisfy 1 <= occ < nlay={nlay}",
            code="E101",
        )
    base = float(botm_col[-1])
    bed_hi = _bed_ceiling(float(top) - occ * float(min_thickness), stage_max)
    bed_lo = base + (nlay - occ) * float(min_thickness)
    if bed_lo > bed_hi:
        raise ConfigError(
            f"regrade_column_to_bed: column too thin (top={top}, base={base}) to hold "
            f"{occ} cap and {nlay - occ} active layers at min_thickness={min_thickness}",
            code="E101",
        )
    bed_clamped = float(np.clip(bed, bed_lo, bed_hi))
    new_botm = botm_col.copy()
    new_botm[:occ] = _regrade_segment(
        orig_top=float(top),
        orig_bottoms=botm_col[:occ],
        top_edge=float(top),
        bot_edge=bed_clamped,
        min_thickness=float(min_thickness),
    )
    new_botm[occ:] = _regrade_segment(
        orig_top=float(botm_col[occ - 1]),
        orig_bottoms=botm_col[occ:],
        top_edge=bed_clamped,
        bot_edge=base,
        min_thickness=float(min_thickness),
    )
    return new_botm


def regrade_column_active_top(
    *,
    orig_top: float,
    botm_col: np.ndarray,
    bed: float,
    min_thickness: float,
    stage_max: float | None = None,
) -> tuple[float, np.ndarray]:
    """Re-grade one marnage column: the cell stays active, its top becomes the bed."""
    botm_col = np.asarray(botm_col, dtype=float)
    nlay = botm_col.size
    base = float(botm_col[-1])
    bed_hi = _bed_ceiling(float(orig_top), stage_max)
    bed_lo = base + nlay * float(min_thickness)
    if bed_lo > bed_hi:
        raise ConfigError(
            f"regrade_column_active_top: column too thin (top={orig_top}, base={base}) for "
            f"{nlay} layers at min_thickness={min_thickness}",
            code="E101",
        )
    bed_clamped = float(np.clip(bed, bed_lo, bed_hi))
    new_botm = _regrade_segment(
        orig_top=float(orig_top),
        orig_bottoms=botm_col,
        top_edge=bed_clamped,
        bot_edge=base,
        min_thickness=float(min_thickness),
    )
    return bed_clamped, new_botm


def _lake_bed_layers(idomain_col: np.ndarray, occupied_layers: int) -> np.ndarray:
    """The layers a carve re-grades: the cap, plus the non-pass-through below."""
    column = np.asarray(idomain_col)
    layers = np.arange(column.size)
    return layers[(layers < occupied_layers) | (column != -1)]


def _flat_pass_through(
    top: float, layers: np.ndarray, bottoms: np.ndarray, nlay: int
) -> np.ndarray:
    """Bottoms of a column whose left-out layers sit flat on the cell above."""
    out = np.empty(nlay, dtype=float)
    upper = float(top)
    kept = dict(zip((int(k) for k in layers), (float(b) for b in bottoms), strict=True))
    for lay in range(nlay):
        upper = kept.get(lay, upper)
        out[lay] = upper
    return out


def carve_lake_bed(
    column: Column,
    grid: Grid,
    cells_by_lake: Mapping[str, Sequence[int]],
    area_by_lake: Mapping[str, Mapping[int, float]],
    lakes: Mapping[str, LakeOptions],
    *,
    bathymetry: Mapping[str, Raster],
    abacus: Mapping[str, Mapping[str, Sequence[float]]],
) -> tuple[Column, dict[str, LakeBed]]:
    """Carve the bed of every lake with `bed_reconstruction`.

    Returns the new `Column` (top and botm re-graded on the lake cells, idomain
    untouched) and one `LakeBed` per carved lake.
    """
    targets = {
        lake_id: lakes[lake_id]
        for lake_id in cells_by_lake
        if lakes[lake_id].enabled
        and lakes[lake_id].bed_reconstruction is not None
        and lakes[lake_id].bed_reconstruction.enabled
    }
    if not targets:
        return column, {}
    top = np.asarray(column.top, dtype=float).reshape(-1).copy()
    botm = np.asarray(column.botm, dtype=float).copy()
    idomain = np.asarray(column.idomain)
    areas = grid.area
    nlay = int(botm.shape[0])
    beds: dict[str, LakeBed] = {}
    for lake_id, options in targets.items():
        where = f"flow.sinks_sources.lakes.{lake_id}"
        cfg = options.bed_reconstruction
        reconcile = bool(cfg.reconcile_to_abacus)
        min_thickness = float(cfg.min_thickness)
        min_pixels = int(cfg.min_pixels)
        dynamic_area = bool(cfg.dynamic_area)
        raster = bathymetry.get(lake_id)
        if raster is None:
            raise ConfigError(
                f"{where} sets bed_reconstruction but no "
                "lake_bathymetry raster was loaded; declare [data.lake_bathymetry].",
                code="E101",
            )
        cell_ids = [int(c) for c in cells_by_lake[lake_id]]
        occ = max(1, int(options.occupied_layers or 1))
        intersected = area_by_lake.get(lake_id, {})
        area_by_cell = {cid: float(intersected.get(cid, areas[cid])) for cid in cell_ids}
        table = abacus.get(lake_id, {})
        stage_col = [float(v) for v in table.get("stage", [])] or None
        sarea_col = [float(v) for v in table.get("sarea", [])] or None
        volume_col = [float(v) for v in table.get("volume", [])] or None
        full_pool = float(stage_col[-1]) if stage_col else None
        if reconcile and (stage_col is None or sarea_col is None):
            raise ConfigError(
                f"{where} bed_reconstruction.reconcile_to_abacus "
                "is on but no abacus was loaded; declare [data.lake_abacus] or set "
                "reconcile_to_abacus = false.",
                code="E101",
            )
        bed_by_cell, diag = reconstruct_lake_bed(
            grid,
            raster,
            cell_ids,
            area_by_cell,
            abacus_stage=stage_col if reconcile else [0.0, 1.0],
            abacus_sarea=sarea_col if reconcile else [0.0, 1.0],
            reconcile=reconcile,
            min_pixels=min_pixels,
        )
        clamp_shift = 0.0
        occupied_by_cell: dict[int, int] = {}
        if dynamic_area:
            for cid in cell_ids:
                layers = _lake_bed_layers(idomain[:, cid], 0)
                new_top, new_botm = regrade_column_active_top(
                    orig_top=top[cid],
                    botm_col=botm[layers, cid],
                    bed=bed_by_cell[cid],
                    min_thickness=min_thickness,
                    stage_max=full_pool,
                )
                top[cid] = new_top
                botm[:, cid] = _flat_pass_through(new_top, layers, new_botm, nlay)
                clamp_shift = max(clamp_shift, abs(new_top - bed_by_cell[cid]))
                bed_by_cell[cid] = float(new_top)
        else:
            for cid in cell_ids:
                kept_below = np.flatnonzero(idomain[1:, cid] != -1)
                if kept_below.size == 0:
                    raise ConfigError(
                        f"{where} bed_reconstruction: column {cid} has no active layer under "
                        "the lake; lower min_thickness or set [domain.layers] pinch_out = "
                        '"keep_min_thickness".',
                        code="E101",
                    )
                occ_c = int(np.count_nonzero(botm[:, cid] > bed_by_cell[cid]))
                occ_c = max(1, min(occ_c, int(kept_below[-1]) + 1))
                occupied_by_cell[cid] = occ_c
                layers = _lake_bed_layers(idomain[:, cid], occ_c)
                new_botm = regrade_column_to_bed(
                    top=top[cid],
                    botm_col=botm[layers, cid],
                    bed=bed_by_cell[cid],
                    occupied_layers=occ_c,
                    min_thickness=min_thickness,
                    stage_max=full_pool,
                )
                botm[:, cid] = _flat_pass_through(top[cid], layers, new_botm, nlay)
                carved = float(botm[occ_c - 1, cid])
                clamp_shift = max(clamp_shift, abs(carved - bed_by_cell[cid]))
                bed_by_cell[cid] = carved
        diag = {**diag, "bed_clamp_shift_max": float(clamp_shift)}
        sim_volume = sim_sarea = None
        if stage_col is not None:
            sim = simulate_abacus(
                bed_by_cell=bed_by_cell, area_by_cell=area_by_cell, stages=stage_col
            )
            sim_volume = [float(v) for v in sim["volume"]]
            sim_sarea = [float(v) for v in sim["sarea"]]
        beds[lake_id] = LakeBed(
            bed_by_cell=bed_by_cell,
            area_by_cell=area_by_cell,
            occupied_layers=occ,
            occupied_by_cell=occupied_by_cell,
            marnage=dynamic_area,
            abacus_stage=stage_col,
            abacus_sarea=sarea_col,
            abacus_volume=volume_col,
            sim_volume=sim_volume,
            sim_sarea=sim_sarea,
            diagnostics=diag,
        )
    return dataclasses.replace(column, top=top, botm=botm), beds
