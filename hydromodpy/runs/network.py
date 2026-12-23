"""The comparison of the simulated stream network with the mapped one, from arrays or a run.

A groundwater model releases water at seepage cells rather than drawing a river network.
The comparison of Abherve et al. (2023) runs in three steps, so a trial of a calibration and
a sealed run go through the same lines:

    ground    what the geometry reads, SI, one value per face: `ground_of_run` reads it from
              a run folder, `ground_of_model` from the Model and the Site a solve holds;
    prepare   `prepare_network` draws the mapped lines on the mesh, cuts them to the catchment,
              refuses, warns and applies the catchment veto, once per geometry;
    score     `score_release` scores one release (time, face) in m3/s against it, with the
              timestep bounds in seconds since 1970, no disk and no xarray.

`score_network` is what a user calls on a run beside the score on a gauge, and
`network_criterion` keeps its rich dict as a thin reader over the same three functions. The
simulated network is the downslope closure of the seeping cells on the priority-flooded model
top (`terrain/network.py`); a transient run is scored through its yearly extent masks
(`terrain/network_extent.py`). Units: fluxes in m3/s, lengths in m, areas in m2.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

import numpy as np

from hydromodpy.budget import mean_rate
from hydromodpy.errors import NotFoundError, TerrainError
from hydromodpy.grid import Grid
from hydromodpy.mesh.cells import line_crossing_cell_mask, vector_cell_mask
from hydromodpy.model import Model
from hydromodpy.runs.network_options import MapWarnings, NetworkOptions, parse_visible_flow
from hydromodpy.runs.run import Run
from hydromodpy.runs.score import steps_in
from hydromodpy.scoring import METRICS, distance_gap, distance_mean
from hydromodpy.terrain.dem import Site
from hydromodpy.terrain.network import (
    NetworkGeometry,
    SeepageDistanceResult,
    ValidityLength,
    build_network_geometry,
    build_simulated_network,
    geometry_validity_length,
    score_on_geometry,
    specific_seepage_threshold,
    weighted_pair,
)
from hydromodpy.terrain.network_extent import (
    CalendarYears,
    calendar_years,
    dry_steps,
    extent_masks,
    extent_network,
    flowing_cells,
    flowing_steps,
    yearly_flow_counts,
)
from hydromodpy.terrain.network_heads import (
    HeadsSettings,
    head_indices,
    network_head_candidates,
)
from hydromodpy.terrain.streams import cut_network, table_name
from hydromodpy.time import lengths

SECONDS_PER_DAY = 86_400.0

DAYS_PER_MONTH = 365.25 / 12
"""The nominal month the durations of the options are read with."""


# -- the ground: what the geometry reads ---------------------------------------------------------


@dataclass(frozen=True)
class NetworkGround:
    """What the network geometry reads, SI, one value per face.

    Parameters
    ----------
    grid : Grid
        Mesh of the run.
    altitude : np.ndarray
        Ground elevation of each face, in m.
    area : np.ndarray
        Area of each face, in m2.
    active : np.ndarray
        True on the cells with an active layer.
    open_water : np.ndarray | None
        True on the surface-water cells, None when there are none.
    outlet_face : int | None
        Cell the descent closes on, None without one.
    catchment : object | None
        Delineated polygon in the grid CRS, None without one.
    mean_recharge : float
        Mean recharge, in m/s, NaN when unknown.
    dam_foot : np.ndarray
        Indices of the cells under a dam where a stream starts again, which the map gives no free
        end.
    """

    grid: Grid
    altitude: np.ndarray
    area: np.ndarray
    active: np.ndarray
    open_water: np.ndarray | None
    outlet_face: int | None
    catchment: object | None
    mean_recharge: float
    dam_foot: np.ndarray


def ground_of_run(run: Run) -> NetworkGround:
    """The ground of a sealed run, read from its fields, tables and attributes.

    Parameters
    ----------
    run : Run
        Sealed run.

    Returns
    -------
    NetworkGround
        Ground read from its fields, tables and attributes.
    """
    data = run.dataset()
    grid = run.grid()
    altitude = np.asarray(run.field("ground_altitude").values, dtype="float64").reshape(-1)
    area = np.asarray(run.field("cell_area").values, dtype="float64").reshape(-1)
    activity = np.asarray(run.field("cell_activity").values)
    active = (activity > 0).any(axis=0)
    open_water = (
        np.asarray(data["open_water"].values, dtype=bool).reshape(-1)
        if "open_water" in data
        else None
    )
    outlet_face = (
        int(data["descent_receiver"].attrs["outlet_face"])
        if "descent_receiver" in data and "outlet_face" in data["descent_receiver"].attrs
        else None
    )
    # A basin closed by the largest-basin rule (a synthetic domain) is no delineated
    # catchment, so its polygon neither cuts the map nor vetoes the comparison.
    rule = data["descent_basin"].attrs.get("basin_rule") if "descent_basin" in data else None
    catchment = (
        run.table("catchment").geometry.union_all()
        if "catchment" in run.tables() and rule not in (None, "largest_basin")
        else None
    )
    recharge = (
        float(data.attrs["mean_recharge_m_s"])
        if "mean_recharge_m_s" in data.attrs
        else float("nan")
    )
    feet = data["descent_dam_foot"].values if "descent_dam_foot" in data else ()
    return NetworkGround(
        grid=grid,
        altitude=altitude,
        area=area,
        active=active,
        open_water=open_water,
        outlet_face=outlet_face,
        catchment=catchment,
        mean_recharge=recharge,
        dam_foot=np.asarray(feet, dtype=np.int64),
    )


def ground_of_model(model: Model, site: Site | None = None) -> NetworkGround:
    """The ground of the run a Model gives, equal to `ground_of_run` of that run.

    `site` brings the CRS and the delineated watershed polygon; without one the grid CRS and
    no catchment are read, as a run without a geographic step holds them.

    Parameters
    ----------
    model : Model
        Model of the run.
    site : Site | None, optional
        Site that brings the CRS and the watershed polygon, None without a geographic step. From
        `Scene.site`.

    Returns
    -------
    NetworkGround
        Ground equal to `ground_of_run` of that run.
    """
    grid = model.grid
    if grid.crs is None and site is not None and site.crs is not None:
        grid = replace(grid, crs=site.crs)
    altitude = np.asarray(model.ground, dtype="float64").reshape(-1)
    area = np.asarray(grid.area, dtype="float64")
    active = (np.atleast_2d(np.asarray(model.column.idomain)) > 0).any(axis=0)
    descent = model.descent
    if descent is not None:
        open_water = np.asarray(descent.lake_of) >= 0
        outlet_face = None if descent.basin_outlet is None else int(descent.basin_outlet)
    else:
        open_water = np.zeros(grid.n_cells, dtype=bool)
        for lake in model.lakes:
            open_water[np.asarray(lake.cells, dtype=np.int64)] = True
        outlet_face = None
    delineated = (
        descent is not None and descent.basin is not None and descent.basin_rule != "largest_basin"
    )
    catchment = site.polygons.get("watershed") if delineated and site is not None else None
    recharge = float("nan")
    if model.recharge is not None and model.time is not None:
        recharge = mean_rate(model.recharge, area, lengths(model.time), active & ~open_water)
    feet = () if descent is None else descent.dam_foot
    return NetworkGround(
        grid=grid,
        altitude=altitude,
        area=area,
        active=active,
        open_water=open_water,
        outlet_face=outlet_face,
        catchment=catchment,
        mean_recharge=recharge,
        dam_foot=np.unique(np.asarray(feet, dtype=np.int64)),
    )


# -- the preparation: draw, cut, refuse, warn, veto ------------------------------------------------


@dataclass(frozen=True)
class PreparedNetwork:
    """A drawn and checked comparison, ready to score any release of its ground.

    Parameters
    ----------
    geometry : NetworkGeometry
        Static geometry of the criterion (`terrain/network.py`).
    options : NetworkOptions
        Options it was drawn with.
    period : tuple | None
        Scoring window (start, end), None for all of the record.
    validity : ValidityLength
        Validity length of Eq. 4.
    accuracy_m : float
        That length, in m, against which a distance is read.
    catchment_polygon : object | None
        Delineated polygon in the grid CRS, None without one.
    verdict : tuple[str, ...]
        Geometry-level warnings in words.
    """

    geometry: NetworkGeometry
    options: NetworkOptions
    period: tuple | None
    validity: ValidityLength
    accuracy_m: float
    catchment_polygon: object | None
    verdict: tuple[str, ...]


def observed_cells(grid, lines, *, geometry_crs, rule: str = "crossing") -> np.ndarray:
    """Draw the mapped lines as a boolean cell mask on the mesh.

    With `rule="crossing"` the mask keeps the cells a line crosses between two edge-sharing cell
    centres, one cell wide, as the raster of the paper. With `rule="touch"` it keeps every cell a
    line intersects.

    Parameters
    ----------
    grid : Grid
        Mesh the lines are drawn on. From `NetworkGround.grid`.
    lines : list
        Line geometries of the mapped network. Set in `runs.network.prepare_network`.
    geometry_crs : object
        CRS of the lines. Set in `runs.network.prepare_network`.
    rule : str, optional
        Rasterization rule, "crossing" or "touch". Set in `runs.network.prepare_network`.

    Returns
    -------
    np.ndarray
        One boolean per cell.

    Raises
    ------
    NotFoundError
        When the rule is unknown.
    """
    if rule == "crossing":
        return line_crossing_cell_mask(grid, lines, geometry_crs=geometry_crs).mask
    if rule == "touch":
        return vector_cell_mask(grid, lines, geometry_crs=geometry_crs, rule="touch")
    raise NotFoundError(f"rasterization rule {rule!r}, use 'crossing' or 'touch'", code="E002")


def prepare_network(
    ground: NetworkGround,
    observed,
    options: NetworkOptions | dict,
    period: tuple | None = None,
) -> PreparedNetwork:
    """Draw the mapped network on the mesh of a ground, once.

    The lines are cut to the catchment when `clip_to_catchment`, drawn by `drawn_by`, and the veto
    of `max_catchment_mismatch` is applied.

    Parameters
    ----------
    ground : NetworkGround
        Ground of the run, from `runs.network.ground_of_run` or `runs.network.ground_of_model`.
    observed : GeoDataFrame | np.ndarray
        Mapped lines, reprojected to the grid CRS, or a boolean cell mask.
    options : NetworkOptions | dict
        Network options, or their fields as a dict.
    period : tuple | None, optional
        Scoring window (start, end) the yearly extents are read in, None for all of them.

    Returns
    -------
    PreparedNetwork
        Comparison ready to score any release of this ground.

    Raises
    ------
    NotFoundError
        When the ground has no mean recharge and the seepage threshold is not zero, or the rule is
        unknown.
    TerrainError
        When no line lies inside the catchment, the heads need lines, or the catchment mismatch is
        too large.
    """
    if not isinstance(options, NetworkOptions):
        options = NetworkOptions(**options)
    grid = ground.grid
    polygon = ground.catchment
    frame = observed if hasattr(observed, "geometry") else None
    if frame is not None and polygon is not None and options.clip_to_catchment:
        frame = cut_network(frame, polygon, grid.crs)
        if len(frame) == 0:
            raise TerrainError(
                "the mapped network has no line inside the catchment; check its geometry and "
                "the catchment polygon, or set clip_to_catchment = false",
                code="E1002",
            )
    recharge = ground.mean_recharge
    if options.seepage_threshold == 0.0 and not np.isfinite(recharge):
        recharge = 0.0  # a zero threshold needs no recharge
    if not np.isfinite(recharge):
        raise NotFoundError(
            "the ground carries no mean recharge, which scales the threshold of a stream",
            code="E002",
        )
    catchment_mask = (
        vector_cell_mask(grid, [polygon], geometry_crs=grid.crs, rule="centroid")
        if polygon is not None
        else None
    )
    outlet_xy = (
        (
            float(grid.centres[int(ground.outlet_face)][0]),
            float(grid.centres[int(ground.outlet_face)][1]),
        )
        if ground.outlet_face is not None
        else None
    )
    common = dict(
        topography=ground.altitude,
        face_node_connectivity=grid.cells,
        cell_centroids=grid.centres,
        cell_area_m2=ground.area,
        mean_recharge_m_s=recharge,
        tau_specific_ratio=options.seepage_threshold,
        inactive_mask=~ground.active,
        excluded=ground.open_water,
        delineated_catchment=catchment_mask,
        delineated_outlet_xy=outlet_xy,
        diagonal_neighbors=options.neighbours == "D8",
        observed_position_accuracy_m=options.position_accuracy,
        descent=options.descent,
    )
    if options.drawn_by == "heads":
        if frame is None:
            raise TerrainError(
                "drawn_by = 'heads' needs a GeoDataFrame of lines to take the free ends of, "
                "not a cell mask",
                code="E1003",
            )
        crs = frame.crs if frame.crs is not None else grid.crs
        candidates = network_head_candidates(
            list(frame.geometry),
            mesh_crs=grid.crs,
            geometry_crs=crs,
            cut_outline=polygon if polygon is not None and options.clip_to_catchment else None,
            cut_crs=grid.crs,
            forced_cells=ground.dam_foot,
            map_lines=options.map_lines,
        )
        settings = HeadsSettings(
            snap_radius_m=options.heads_radius, min_drained_area_m2=options.heads_min_area
        )
        geometry = build_network_geometry(heads=(candidates, settings), **common)
    else:
        if frame is not None:
            crs = frame.crs if frame.crs is not None else grid.crs
            mask = observed_cells(
                grid, list(frame.geometry), geometry_crs=crs, rule=options.drawn_by
            )
        else:
            mask = np.asarray(observed, dtype=bool).reshape(-1)
        geometry = build_network_geometry(observed=mask, **common)

    limit = options.max_catchment_mismatch
    mismatch = geometry.catchment_mismatch
    if limit is not False and np.isfinite(mismatch) and mismatch > limit:
        raise TerrainError(
            f"the scored catchment differs from the delineated polygon by "
            f"{100.0 * mismatch:.1f}% of its area, above max_catchment_mismatch = {limit}; "
            "move the outlet or coarsen the mesh, or set max_catchment_mismatch = false",
            code="E1002",
        )
    validity = geometry_validity_length(geometry, options.valid_length)
    return PreparedNetwork(
        geometry=geometry,
        options=options,
        period=period,
        validity=validity,
        accuracy_m=validity.length_m,
        catchment_polygon=polygon,
        verdict=_geometry_verdict(geometry, options.map_warnings),
    )


def under_recharge(prepared: PreparedNetwork, model: Model) -> PreparedNetwork:
    """The same comparison with the seepage threshold of the recharge of another Model.

    The mapped streams and the ground do not move, only the flux above which a cell seeps.

    Parameters
    ----------
    prepared : PreparedNetwork
        Comparison from `runs.network.prepare_network`.
    model : Model
        Model whose mean recharge sets the new seepage threshold.

    Returns
    -------
    PreparedNetwork
        Comparison with the new threshold, or `prepared` itself when the recharge is the same.
    """
    geometry = prepared.geometry
    recharge = ground_of_model(model).mean_recharge
    if recharge == geometry.mean_recharge_m_s:
        return prepared
    threshold = specific_seepage_threshold(
        geometry.cell_area_m2, recharge, ratio=prepared.options.seepage_threshold
    )
    moved = replace(geometry, threshold_m3_s=threshold, mean_recharge_m_s=recharge)
    return replace(prepared, geometry=moved)


def _geometry_verdict(geometry: NetworkGeometry, warnings: MapWarnings) -> tuple[str, ...]:
    """The warnings of the drawn map, in words: its closure and how much of it was clipped.

    Parameters
    ----------
    geometry : NetworkGeometry
        Drawn geometry of the comparison. Set in `runs.network.prepare_network`.
    warnings : MapWarnings
        Limits of the map warnings, from `NetworkOptions.map_warnings`.

    Returns
    -------
    tuple[str, ...]
        Warnings in words, empty when there are none.
    """
    verdict: list[str] = []
    alpha = geometry.alpha_obs_closure
    alpha_catchment = geometry.alpha_obs_closure_catchment
    outside = geometry.frac_obs_outside_catchment
    if np.isfinite(alpha_catchment) and alpha_catchment < warnings.closure_threshold:
        verdict.append(
            f"the mapped network closes on {alpha_catchment:.2f} of its cells inside the "
            f"catchment, below {warnings.closure_threshold:.2f}, so the distances carry a "
            "map-versus-top disagreement on top of the hydrogeology"
        )
    gap = (
        abs(alpha_catchment - alpha)
        if np.isfinite(alpha_catchment) and np.isfinite(alpha)
        else float("nan")
    )
    if np.isfinite(gap) and outside > warnings.clipping_share and gap > warnings.clipping_gap:
        verdict.append(
            f"{100.0 * outside:.0f}% of the mapped cells sit outside the scored catchment and "
            f"move the closure ratio by {gap:.3f} ({alpha:.3f} on the mesh against "
            f"{alpha_catchment:.3f} on the scored support); read the catchment one or clip the map"
        )
    trace = geometry.heads
    if trace is not None and trace.n_lost:
        verdict.append(
            f"{trace.n_lost} of {trace.head_cell.size} head(s) of the map landed on no cell "
            f"draining at least {trace.settings.min_drained_area_m2 / 1.0e6:g} km2 within "
            f"{trace.settings.snap_radius_m:g} m: the reaches under them are not drawn, so K reads "
            "higher than this map says; widen heads_radius or lower heads_min_area"
        )
    return tuple(verdict)


# -- the score: one release against the prepared map -------------------------------------------------


@dataclass(frozen=True)
class NetworkScore:
    """The score of one release against the prepared mapped network.

    Parameters
    ----------
    signed : float
        D_so - D_os in m, signed as in `terrain/network.py`, and minus the longest descent when the
        simulated network is empty.
    gap : float
        Value of `scoring.distance_gap` on the weighted pair.
    mean : float
        Value of `scoring.distance_mean` on the weighted pair, NaN when the simulated network is
        empty.
    verdict : tuple[str, ...]
        Warnings in words.
    components : dict[str, float]
        Components of the trial score.
    years : tuple[int, ...]
        Complete calendar years that were scored.
    frequency : np.ndarray
        Share of the timesteps each face flows, (face,).
    """

    signed: float
    gap: float
    mean: float
    verdict: tuple[str, ...]
    components: dict[str, float]
    years: tuple[int, ...]
    frequency: np.ndarray


def score_release(prepared: PreparedNetwork, release, bounds) -> NetworkScore:
    """Score one release against the prepared mapped network.

    It is cheap, with no disk and no xarray. The simulated network is the one `options.state` names,
    read in the period of `prepared`. With 'auto', a transient release with complete calendar years
    takes the maximal yearly extent and any other one the last state. A period without a complete
    year is refused for 'auto', so write state = 'last' to read its last step.

    Parameters
    ----------
    prepared : PreparedNetwork
        Comparison from `runs.network.prepare_network`.
    release : np.ndarray
        Release (face,) or (time, face), in m3/s. From `Outputs.field` or
        `runs.network._release_and_bounds`.
    bounds : np.ndarray | None
        Timestep bounds (time, 2) in seconds since 1970 (datetime64 reads as such), None when the
        release has no dates. From `runs.network._release_and_bounds` or set in
        `calibration.targets.score_network_target`.

    Returns
    -------
    NetworkScore
        Distances, verdict, components, scored years and flow frequency.

    Raises
    ------
    TerrainError
        When the shapes, the time bounds, the state date or the period do not fit the release.
    """
    geometry = prepared.geometry
    options = prepared.options
    flux = np.asarray(release, dtype="float64")
    if flux.ndim == 1:
        stack = flux.reshape(1, -1)
    elif flux.ndim == 2:
        stack = flux
    else:
        raise TerrainError(
            f"release has shape {flux.shape}, expected (face,) or (time, face)", code="E1003"
        )
    n_cells = int(geometry.metric.graph.active.size)
    if stack.shape[1] != n_cells:
        raise TerrainError(
            f"release holds {stack.shape[1]} cells, expected {n_cells} for the mesh", code="E1003"
        )
    threshold = geometry.threshold_m3_s
    visible_discharge_m3_s, outlet_share = parse_visible_flow(options.visible_flow)
    edges = _edges_of(bounds, stack.shape[0])
    inside, years = scored_window(options.state, prepared.period, edges, stack.shape[0])

    state = options.state
    if state == "auto":
        state = "maximal" if (stack.shape[0] > 1 and years is not None and years.years) else "last"
    if state in ("maximal", "minimal"):
        counts = yearly_flow_counts(
            stack,
            years=years,
            threshold_m3_s=threshold,
            metric=geometry.metric,
            visible_discharge_m3_s=visible_discharge_m3_s,
            outlet_share=outlet_share,
            outlet=geometry.outlet,
        )
        step_days = _step_days(edges, years)
        masks = extent_masks(
            counts,
            maximal_flowing_steps=flowing_steps(options.flowing_at_least, step_days),
            minimal_dry_steps=dry_steps(options.dry_at_most, step_days),
            year_quorum=options.year_quorum,
        )
        simulated = extent_network(masks, state, threshold_m3_s=threshold)
        scored_years = tuple(years.years)
    elif state == "last":
        simulated = build_simulated_network(
            stack[inside], threshold_m3_s=threshold, metric=geometry.metric
        )
        scored_years = ()
    else:
        if edges is None:
            raise TerrainError(
                f"state = {state!r} is a date but the release carries no time bounds", code="E1003"
            )
        instant = np.datetime64(state, "ns")
        if instant < edges[0] or instant > edges[-1]:
            raise TerrainError(
                f"state {state} is outside the record {edges[0]} to {edges[-1]}", code="E1003"
            )
        index = max(int(edges.searchsorted(instant, side="left")) - 1, 0)
        simulated = build_simulated_network(
            stack[index], threshold_m3_s=threshold, metric=geometry.metric
        )
        scored_years = ()

    scored = score_on_geometry(
        simulated, geometry, weighting=options.weighting, validity_length_m=options.valid_length
    )
    pair = weighted_pair(scored)
    frequency = flowing_cells(
        stack[inside],
        threshold_m3_s=threshold,
        metric=geometry.metric,
        visible_discharge_m3_s=visible_discharge_m3_s,
        outlet_share=outlet_share,
        outlet=geometry.outlet,
    ).flowing.mean(axis=0)
    return NetworkScore(
        signed=float(scored.signed_gap),
        gap=distance_gap(pair),
        # An empty network whose map lies all on the longest descent gives the pair (0, L_cap)
        mean=distance_mean(pair) if scored.status == "ok" else float("nan"),
        verdict=prepared.verdict + _score_verdict(scored, prepared.validity),
        components={key: float(value) for key, value in scored.components.items()}
        | ({} if geometry.heads is None else head_indices(geometry.heads)),
        years=scored_years,
        frequency=np.asarray(frequency, dtype="float64"),
    )


def scored_window(
    state: str, period: tuple | None, edges: np.ndarray | None, n_times: int
) -> tuple[np.ndarray, CalendarYears | None]:
    """Find the steps of a release that a period holds and its complete calendar years.

    A steady release is one state, whatever the period.

    Parameters
    ----------
    state : str
        State of the network asked: "auto", "maximal", "minimal", "last" or a date. From
        `NetworkOptions.state` or `PreparedNetwork.options`.
    period : tuple | None
        Scoring window (start, end), None for the whole record. From `PreparedNetwork.period` or
        `Scene.period`.
    edges : np.ndarray | None
        Dates of the step edges (n_times + 1,), None without dates. From `runs.network._edges_of` or
        set in `calibration.targets.prepare_network_target`.
    n_times : int
        Number of steps of the release. From `calibration.targets._steps` or set in
        `runs.network.score_release`.

    Returns
    -------
    inside : np.ndarray
        Boolean mask of the steps in the period.
    years : CalendarYears | None
        Complete calendar years, None without dates.

    Raises
    ------
    TerrainError
        When the period holds no step, has no dates to read, or holds no complete year that `state`
        needs.
    """
    inside = np.ones(n_times, dtype=bool)
    if n_times == 1:
        period = None
    if period is not None:
        if edges is None:
            raise TerrainError(
                f"the period {period} needs dated steps; give the time bounds", code="E1003"
            )
        inside = steps_in(edges[:-1], edges[1:], "mean", period)
    years = None if edges is None else calendar_years(edges, window=period)
    needs_years = state in ("maximal", "minimal") or (state == "auto" and period is not None)
    if needs_years and (years is None or not years.years):
        raise TerrainError(
            f"state = {state!r} needs complete calendar years and the period holds none; "
            "widen the period or use state = 'last'",
            code="E1002",
        )
    if not inside.any():
        raise TerrainError(
            f"the period {period} holds no whole step of the run; widen the period", code="E1002"
        )
    return inside, years


def _edges_of(bounds, n_times: int) -> np.ndarray | None:
    """The (n_times + 1,) datetime64[ns] edges of the (time, 2) bounds, seconds since 1970.

    Parameters
    ----------
    bounds : np.ndarray | None
        Bounds (time, 2) in seconds since 1970 or datetime64, None without dates. From
        `runs.network._release_and_bounds` or set in `calibration.targets.score_network_target`.
    n_times : int
        Number of steps of the release. Set in `runs.network.score_release`.

    Returns
    -------
    np.ndarray | None
        Step edges (n_times + 1,) in datetime64[ns], None without bounds.

    Raises
    ------
    TerrainError
        When the shape is not (n_times, 2) or the times do not increase.
    """
    if bounds is None:
        return None
    raw = np.asarray(bounds)
    if raw.dtype.kind == "M":
        raw = raw.astype("datetime64[s]").astype("int64")
    if raw.ndim != 2 or raw.shape != (n_times, 2):
        raise TerrainError(
            f"time bounds have shape {raw.shape}, expected ({n_times}, 2) in seconds since 1970",
            code="E1003",
        )
    seconds = raw.astype("int64")
    edges = seconds.astype("datetime64[s]").astype("datetime64[ns]")
    span = np.concatenate([edges[:, 0], edges[-1:, 1]])
    if np.any(np.diff(span) <= np.timedelta64(0, "ns")):
        raise TerrainError("time bounds do not increase; check the time axis", code="E1003")
    return span


def _step_days(edges: np.ndarray, years: CalendarYears) -> float:
    """The nominal length of a step of the scored years, in days.

    Steps of whole months count 30.4375 days a month, so "1 month" is one monthly step and
    "1 year" one yearly step, whatever the calendar gives them. Other steps count their length.

    Parameters
    ----------
    edges : np.ndarray
        Dates of the step edges, datetime64. From `runs.network._edges_of`.
    years : CalendarYears
        Complete calendar years that are scored. From `runs.network.scored_window`.

    Returns
    -------
    float
        Nominal step length in days. Steps of whole months count 30.4375 days a month.
    """
    steps = np.concatenate(years.steps)
    begins, ends = edges[steps], edges[steps + 1]
    first_month, last_month = begins.astype("datetime64[M]"), ends.astype("datetime64[M]")
    months = (last_month - first_month).astype(int)
    if months[0] > 0 and np.all(months == months[0]):
        if np.all(begins - first_month == ends - last_month):
            return float(months[0]) * DAYS_PER_MONTH
    return float(np.mean((ends - begins) / np.timedelta64(1, "s"))) / SECONDS_PER_DAY


def _score_verdict(scored: SeepageDistanceResult, validity: ValidityLength) -> tuple[str, ...]:
    """Write the warning of one score in words.

    It reports an empty network, or a mean distance above the valid length.

    Parameters
    ----------
    scored : SeepageDistanceResult
        Distances of the simulated network to the mapped one. From
        `terrain.network.score_on_geometry`.
    validity : ValidityLength
        Validity length of the map. From `PreparedNetwork.validity`.

    Returns
    -------
    tuple[str, ...]
        One sentence, or an empty tuple.
    """
    components = scored.components
    if scored.status == "empty_network":
        return (
            "the simulated network is empty, its signed gap is minus the longest descent "
            f"({components['L_cap']:.1f} m)",
        )
    optimal = float(components["D_optim"])
    if np.isfinite(optimal) and optimal > validity.length_m:
        return (
            f"the simulated network lies {optimal:.0f} m from the mapped one, more than the "
            f"{validity.length_m:.0f} m the map can tell",
        )
    return ()


# -- the readers on a sealed run --------------------------------------------------------------------


def _release_and_bounds(run: Run) -> tuple[np.ndarray, np.ndarray | None]:
    """The stored release (time, face) in m3/s and the timestep bounds of a run.

    Parameters
    ----------
    run : Run
        Sealed run.

    Returns
    -------
    release : np.ndarray
        Stored groundwater release (time, face), in m3/s.
    bounds : np.ndarray | None
        Timestep bounds, None when the run stores none.
    """
    data = run.dataset()
    release = np.asarray(run.field("groundwater_release").values, dtype="float64")
    bounds = np.asarray(data["time_bounds"].values) if "time_bounds" in data else None
    return release, bounds


def flowing_of_run(
    run: Run,
    *,
    visible_flow: str | None = None,
    seepage_threshold: float | None = None,
) -> tuple[np.ndarray, NetworkGeometry]:
    """The cells that flow at each saved step of a run, (time, face), without a mapped network.

    A cell seeps above `seepage_threshold` times the mean recharge, and flows when the release
    routed to it reaches `visible_flow`. Both default to the ones of `NetworkOptions`. The geometry
    holds the graph, the outlet and the catchment.

    Parameters
    ----------
    run : Run
        Sealed run.
    visible_flow : str | None, optional
        Release from which a seeping cell flows, None for the default of `NetworkOptions`.
    seepage_threshold : float | None, optional
        Seepage threshold as a multiple of the mean recharge, None for the default of
        `NetworkOptions`.

    Returns
    -------
    flowing : np.ndarray
        Boolean array (time, face) of the flowing cells.
    geometry : NetworkGeometry
        Geometry with the graph, the outlet and the catchment.
    """
    ground = ground_of_run(run)
    asked = {"visible_flow": visible_flow, "seepage_threshold": seepage_threshold}
    options = NetworkOptions(
        max_catchment_mismatch=False, **{k: v for k, v in asked.items() if v is not None}
    )
    geometry = prepare_network(ground, ground.active, options).geometry
    release, _ = _release_and_bounds(run)
    visible, outlet_share = parse_visible_flow(options.visible_flow)
    state = flowing_cells(
        release,
        threshold_m3_s=geometry.threshold_m3_s,
        metric=geometry.metric,
        visible_discharge_m3_s=visible,
        outlet_share=outlet_share,
        outlet=geometry.outlet,
    )
    return np.atleast_2d(state.flowing), geometry


def _observed_of_run(run: Run, observed: Any):
    """A hydrography role of the run as the table of lines it stores, or `observed` itself.

    Parameters
    ----------
    run : Run
        Run that stores the hydrography.
    observed : Any
        Name of a hydrography role of the run, or the lines or the mask themselves.

    Returns
    -------
    GeoDataFrame | np.ndarray
        Stored table of lines, or `observed` unchanged.
    """
    return run.table(table_name(observed)) if isinstance(observed, str) else observed


def score_network(
    run: Run,
    observed="reference",
    metric: str = "distance_gap",
    period: tuple | None = None,
    **options,
) -> float:
    """The score of one metric on the stream network a run simulates, a plain float.

    Parameters
    ----------
    run : Run
        Sealed run.
    observed : str | GeoDataFrame | np.ndarray, optional
        Hydrography role stored in the run, GeoDataFrame of lines or boolean cell mask, "reference"
        by default.
    metric : str, optional
        Network metric of `scoring.METRICS`, "distance_gap" by default.
    period : tuple | None, optional
        Scoring window (start, end), None for the whole record.
    **options : object
        Fields of `NetworkOptions`.

    Returns
    -------
    float
        Value of the metric.

    Raises
    ------
    NotFoundError
        When the metric does not score a network.
    """
    row = METRICS.get(str(metric))
    if row is None or not row.network:
        names = ", ".join(name for name, item in METRICS.items() if item.network)
        raise NotFoundError(
            f"metric {metric!r} does not score a network, use one of {names}", code="E002"
        )
    prepared = prepare_network(
        ground_of_run(run),
        _observed_of_run(run, observed),
        NetworkOptions(**options),
        period=period,
    )
    release, bounds = _release_and_bounds(run)
    score = score_release(prepared, release, bounds)
    return score.gap if str(metric) == "distance_gap" else score.mean


def network_criterion(
    run: Run,
    observed="reference",
    *,
    period: tuple | None = None,
    **options,
) -> dict:
    """Score the stream network a run simulates against the mapped network `observed`.

    Parameters
    ----------
    run : Run
        Sealed run.
    observed : str | GeoDataFrame | np.ndarray, optional
        Hydrography role stored in the run (the table `stream_network_observed` for "reference"),
        GeoDataFrame of lines or boolean cell mask.
    period : tuple | None, optional
        Scoring window (start, end) of the yearly extents, None for all of them.
    **options : object
        Fields of `NetworkOptions`.

    Returns
    -------
    dict
        `distance_gap`, `distance_mean`, the score components (D_so, D_os, J, D_optim, r_optim,
        ...), the verdict, the scored years and `flow_frequency` per cell as a DataArray on the face
        axis.
    """
    import xarray as xr

    prepared = prepare_network(
        ground_of_run(run),
        _observed_of_run(run, observed),
        NetworkOptions(**options),
        period=period,
    )
    release, bounds = _release_and_bounds(run)
    score = score_release(prepared, release, bounds)
    return {
        "mode": "extent" if score.years else "one_state",
        "distance_gap": score.gap,
        "distance_mean": score.mean,
        **score.components,
        "verdict": score.verdict,
        "years": score.years,
        "flow_frequency": xr.DataArray(score.frequency, dims=("face",), name="flow_frequency"),
    }
