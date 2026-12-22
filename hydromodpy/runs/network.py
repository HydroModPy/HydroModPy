"""The comparison of the simulated stream network with the mapped one, read from a run.

A groundwater model releases water at seepage cells rather than drawing a river network.
The simulated network is the downslope closure of those cells on the priority-flooded
model top (`terrain/network.py`); the mapped network is the hydrography table the run
stores (`terrain/streams.py`), drawn on the mesh cells. The criterion of Abherve et al.
(2023) compares them through two mean descent lengths, D_so from the simulated to the
mapped network and D_os the other way, and the metrics `distance_gap` and `distance_mean`
of `scoring.py` reduce the pair. A transient run is scored through its yearly extent masks
(`terrain/network_extent.py`): a cell flows in a year when it carries the visible discharge
in enough of its steps, and the frequency of flow over the periods is the share of steps
each cell flows.

`network_criterion` reads everything from the run folder: the mesh, the ground, the cell
activity, the stored budget terms (summed into the release), the mean recharge, the open water,
the descent outlet and the mapped lines. Units: fluxes in m3/s, lengths in m, areas in m2.
"""

from __future__ import annotations

import numpy as np

from hydromodpy.errors import NotFoundError
from hydromodpy.mesh.cells import line_crossing_cell_mask, vector_cell_mask
from hydromodpy.runs.run import Run
from hydromodpy.scoring import distance_gap, distance_mean
from hydromodpy.terrain.network import (
    build_network_geometry,
    build_simulated_network,
    score_on_geometry,
    weighted_pair,
)
from hydromodpy.terrain.network_extent import (
    calendar_years,
    extent_masks,
    extent_network,
    flowing_cells,
    yearly_flow_counts,
)
from hydromodpy.terrain.streams import cut_network, table_name

DEFAULT_TAU_SPECIFIC_RATIO = 1.0e-4
"""Default fraction of the mean basin recharge a releasing cell must exceed to seed a
stream: tau_s(n) = ratio * R_mean * a_n, a specific flux in m3/s."""

VISIBLE_FLOW_M3_S = 1.0e-3
"""1 L/s: the routed discharge a cell must carry to count as flowing in a yearly extent
mask. The low end of the field zero-flow thresholds in use (1 to 3 L/s) and of the
simulated discharges compared in the literature (10 L/s)."""

DEFAULT_YEAR_QUORUM = 0.5
"""Share of the scored years a cell must meet the extent rule in, to enter the
climatological mask."""


def observed_cells(grid, lines, *, geometry_crs, rule: str = "crossing") -> np.ndarray:
    """The boolean cell mask the mapped lines draw on the mesh. `rule="crossing"` keeps the
    cells a line crosses between two edge-sharing cell centres (one cell wide, the raster
    of the paper); `rule="touch"` keeps every cell the line intersects."""
    if rule == "crossing":
        return line_crossing_cell_mask(grid, lines, geometry_crs=geometry_crs).mask
    if rule == "touch":
        return vector_cell_mask(grid, lines, geometry_crs=geometry_crs, rule="touch")
    raise NotFoundError(f"rasterization rule {rule!r}, use 'crossing' or 'touch'", code="E002")


def flow_frequency(
    release: np.ndarray,
    *,
    threshold_m3_s: np.ndarray,
    metric,
    visible_discharge_m3_s: float = VISIBLE_FLOW_M3_S,
    outlet: int | None = None,
) -> np.ndarray:
    """The share of the timesteps each cell flows, (n_cells,): the mean of the flowing mask
    over the time axis of `release` (m3/s). A cell seeps above `threshold_m3_s` and flows
    when its routed discharge reaches `visible_discharge_m3_s`."""
    state = flowing_cells(
        release,
        threshold_m3_s=threshold_m3_s,
        metric=metric,
        visible_discharge_m3_s=visible_discharge_m3_s,
        outlet=outlet,
    )
    return state.flowing.mean(axis=0)


def network_criterion(
    run: Run,
    observed="reference",
    *,
    tau_specific_ratio: float = DEFAULT_TAU_SPECIFIC_RATIO,
    weighting: str = "cell",
    rasterization: str = "crossing",
    visible_discharge_m3_s: float = VISIBLE_FLOW_M3_S,
    window: tuple | None = None,
) -> dict:
    """Score the stream network a run simulates against the mapped network `observed`.

    `observed` is a hydrography role stored in the run ("reference" by default, the table
    `stream_network_observed`), a GeoDataFrame of lines, or a boolean
    cell mask. A transient run is scored on the maximal yearly extent mask of its complete
    calendar years (`window`, all of them by default); a one-step run on its single state.
    The returned dict holds `distance_gap` and `distance_mean` of `scoring.py`, the
    components of the score (D_so, D_os, J, D_optim, r_optim, ...), the scored years and the
    `flow_frequency` per cell as a DataArray on the face axis.
    """
    import xarray as xr

    data = run.dataset()
    grid = run.grid()
    ground = np.asarray(run.field("ground_altitude").values, dtype="float64")
    areas = np.asarray(run.field("cell_area").values, dtype="float64")
    activity = np.asarray(run.field("cell_activity").values)
    inactive = ~((activity > 0).any(axis=0))
    release = np.asarray(run.field("groundwater_release").values, dtype="float64")

    edges = None
    if "time_bounds" in data:
        bounds = np.asarray(data["time_bounds"].values)
        edges = np.concatenate([bounds[:, 0], bounds[-1:, 1]])
    if "mean_recharge_m_s" not in data.attrs:
        raise NotFoundError(
            f"{run.name} has no recharge, which scales the threshold of a stream", code="E002"
        )
    recharge = float(data.attrs["mean_recharge_m_s"])

    catchment = None
    if "catchment" in run.tables():
        polygon = run.table("catchment").geometry.union_all()
        catchment = vector_cell_mask(grid, [polygon], geometry_crs=grid.crs, rule="centroid")
    if isinstance(observed, str):
        frame = run.table(table_name(observed))
        if catchment is not None:
            frame = cut_network(frame, polygon, grid.crs)
        lines = list(frame.geometry)
        observed_mask = observed_cells(grid, lines, geometry_crs=grid.crs, rule=rasterization)
    elif hasattr(observed, "geometry"):
        observed_mask = observed_cells(
            grid, list(observed.geometry), geometry_crs=grid.crs, rule=rasterization
        )
    else:
        observed_mask = np.asarray(observed, dtype=bool).reshape(-1)

    outlet_face = (
        data["descent_receiver"].attrs.get("outlet_face") if "descent_receiver" in data else None
    )
    outlet_xy = (
        (float(grid.centres[int(outlet_face)][0]), float(grid.centres[int(outlet_face)][1]))
        if outlet_face is not None
        else None
    )
    excluded = (
        np.asarray(data["open_water"].values, dtype=bool).reshape(-1)
        if "open_water" in data
        else None
    )
    geometry = build_network_geometry(
        topography=ground,
        face_node_connectivity=grid.cells,
        cell_centroids=grid.centres,
        cell_area_m2=areas,
        mean_recharge_m_s=recharge,
        tau_specific_ratio=tau_specific_ratio,
        observed=observed_mask,
        inactive_mask=inactive,
        excluded=excluded,
        delineated_catchment=catchment,
        delineated_outlet_xy=outlet_xy,
    )
    threshold = geometry.threshold_m3_s

    years = calendar_years(edges, window=window) if edges is not None else None
    if release.shape[0] > 1 and years is not None and years.years:
        counts = yearly_flow_counts(
            release,
            years=years,
            threshold_m3_s=threshold,
            metric=geometry.metric,
            visible_discharge_m3_s=visible_discharge_m3_s,
            outlet=geometry.outlet,
        )
        masks = extent_masks(counts, year_quorum=DEFAULT_YEAR_QUORUM)
        simulated = extent_network(masks, "maximal", threshold_m3_s=threshold)
        mode = "extent"
    else:
        simulated = build_simulated_network(
            release, threshold_m3_s=threshold, metric=geometry.metric
        )
        mode = "one_state"
    scored = score_on_geometry(simulated, geometry, weighting=weighting)
    pair = weighted_pair(scored)

    frequency = flow_frequency(
        release,
        threshold_m3_s=threshold,
        metric=geometry.metric,
        visible_discharge_m3_s=visible_discharge_m3_s,
        outlet=geometry.outlet,
    )
    return {
        "mode": mode,
        "distance_gap": distance_gap(pair),
        "distance_mean": distance_mean(pair),
        **scored.components,
        "years": tuple(years.years) if years is not None else (),
        "flow_frequency": xr.DataArray(
            np.asarray(frequency, dtype="float64"), dims=("face",), name="flow_frequency"
        ),
    }
