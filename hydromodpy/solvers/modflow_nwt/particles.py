"""Particle tracking by MODPATH 6 on a solved MODFLOW-NWT flow.

A particle follows the pore velocity of its cell, v = q / n with q the specific discharge
(m/s) MODPATH reads from the cell budget of the flow and n the effective porosity
(`transport.porosity_of`), so a residence time is a length of water path divided by v
(Pollock 1994; USGS TM 6-A41). MODPATH 6 takes the grid, the heads and the budget of the
flow model: `build` brings the files of the solved flow into a work folder of its own,
writes the MODPATH 6 inputs there with flopy, and `run` plays the `mp6` binary there, so
`MPATH6.LOG` lands in the work folder and never in the folder of the user. `read` turns
the pathline file into tracks in the CRS of the mesh, in days.

The release cells come from `release`: `"domain"` (every active cell), `"seepage_clip"`
(the cells whose water table reaches the drain bed, clipped by the catchment of the
descent) or the path of a raster that marks them. Forward particles start at the water
table: MODPATH measures the vertical position of a particle in an unconfined cell from
its bottom up to its head, so zloc 1 is the water table. Backward particles start at
mid-height of the water in the top wet layer. Either way `bore_depth` releases them at depths
under the ground instead, at the water table where a depth is above it. A backward run is
referenced to the end of the last stress period, so its particles leave where the flow ends and
are tracked back to where the water entered. A cell that is dry in every layer releases nothing.

The recharge, the drains and the evapotranspiration cross the top face of their cell
(`TOP_FACE_TERMS`), so a particle sinks under the recharge that falls on it and a backward one
rises to the water table, where its water entered. The other sinks and sources, such as the
wells, are spread inside their cell. A forward particle stops in a constant-head cell, and in a
seepage cell whose drain takes at least the recharge of the cell, both averaged over the run; a
weaker sink is passed (the weak-sink option of MODPATH 6). A backward particle leaves from such
a cell, so no zone stops it.

MODPATH counts x and y from the lower-left corner of the grid and rows of a regular grid
go from the north, so the corner is added back and the tracks are in the CRS of the mesh.
MODPATH time is in the unit the DIS file declares; the tracks are stored in seconds, counted from
the release of the particles, back in time for a backward run.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import numpy as np
from pydantic import field_validator

from hydromodpy.budget import seepage_mask
from hydromodpy.call import Call
from hydromodpy.errors import SolverError
from hydromodpy.model import Model
from hydromodpy.model.boundaries import Drain
from hydromodpy.model.descent import catchment_cells
from hydromodpy.options import Options as OptionsBase
from hydromodpy.options import dev, expert, refuses, user
from hydromodpy.platform import bin_dir, binary_name
from hydromodpy.solvers import Sim, bring, execute, time_limit, work_folder
from hydromodpy.solvers.transport import (
    Duration,
    porosity_of,
    require_porosity,
    tracks_of,
    write_tracks,
)
from hydromodpy.time import lengths
from hydromodpy.units import Length

KIND = "transport"
REQUIRES = (("flow", "modflow_nwt"),)
SUPPORTS = frozenset()
MESHES = frozenset({"regular"})
COLUMN = None
MUTABLE = frozenset()
WRITES = ("particle_tracks",)
BINARIES = ("mp6",)

TRANSPORT = "modpath"
"""The name of this transport in `TRANSPORTS` and in [transport]."""

TOP_FACE_TERMS = ("RECHARGE", "DRAINS", "ET")
"""The budget terms that cross the top face of their cell: rain enters at the water table, and
seepage and vapour leave there. MODPATH spreads the others inside the cell."""

TOP_FACE = 6
"""IFACE of the top face of a cell."""

STOP_ZONE = 1
"""Zone value where a particle stops, written in the zone array of the simulation file."""

DIS_ITMUNI_S = {0: 1.0, 1: 1.0, 2: 60.0, 3: 3600.0, 4: 86400.0, 5: 365.25 * 86400.0}
"""Seconds of one time unit of the DIS ITMUNI code; 0 means undeclared, the run writes seconds."""

FLOW_FILES = (".nam", ".dis", ".bas", ".upw", ".hds", ".cbc")
"""What MODPATH 6 and the flopy load of the flow open, brought into the work folder."""

LOC_DTYPE = [
    ("k", np.int64),
    ("i", np.int64),
    ("j", np.int64),
    ("xloc", np.float64),
    ("yloc", np.float64),
    ("zloc", np.float64),
]
"""One release row: layer, row, column and the position within the cell, 0 to 1 from the
lower-left corner and from the bottom of the cell."""

# --- the options ------------------------------------------------------------------------------


class Options(OptionsBase):
    """[transport.<label>] with solver = "modpath": the release of the particles and the direction."""

    ties = (refuses("bore_depth", "zloc_div", why="there is no layer left to divide"),)

    solver: Literal["modpath"] = "modpath"
    release: Literal["domain", "seepage_clip"] | Path = user(
        "domain",
        description='Where the particles leave from: "domain" is every active cell, "seepage_clip" '
        "the cells of the catchment where the aquifer seeps out, and a path is a raster on the grid "
        "of the solver, above zero in the release cells.",
    )
    direction: Literal["forward", "backward"] = user(
        "forward",
        description="Follow the water from where it enters, or go back from where it is at the end of "
        "the run to where it entered.",
    )
    bore_depth: list[Length] | None = user(
        None,
        unset="the water table forward, `backward_height` backward",
        examples=[["10 m", "30 m"]],
        description="Depths under the ground where the particles are released, one particle at each.",
    )
    cell_div: int = user(
        1,
        ge=1,
        description="Particles along each side of a release cell, so 3 releases nine in each cell.",
    )
    zloc_div: bool = user(
        False, description="Release `cell_div` particles over the depth of the water as well."
    )
    backward_height: float = expert(
        0.5,
        ge=0,
        le=1,
        unit="-",
        description="Release height of a backward particle in the water of the highest wet layer: 0 at "
        "its bottom, 1 at the water table.",
    )
    draw: int | None = user(
        None,
        ge=1,
        unset="every particle",
        examples=[500],
        description="Keep this many particles, drawn at random.",
    )
    draw_seed: int = expert(
        20261221,
        ge=0,
        description="Seed of the random draw. The same seed keeps the same particles, another one "
        "says how much a result depends on the draw.",
    )
    every: int | None = user(
        None,
        ge=1,
        unset="every particle",
        examples=[10],
        description="Keep one particle out of this many, in the order of the release.",
    )
    porosity: float | None = user(
        None,
        gt=0,
        le=1,
        unit="-",
        unset="the specific yield, with a warning",
        examples=[0.05],
        description="Effective porosity. A particle moves at the specific discharge over it, so "
        "the travel times are in proportion to it.",
    )
    weak_sinks: Literal["pass", "stop"] = expert(
        "pass",
        description="A cell with a sink that takes less water than the cell receives lets the particle "
        "through, or stops it.",
    )
    weak_sources: Literal["pass", "stop"] = expert(
        "pass",
        description="The same for a source, which a backward particle meets.",
    )
    extend_tracking: bool = expert(
        True,
        description="Go on past the start or the end of the run when its period there is steady, "
        "until the particles leave the aquifer.",
    )
    stop_travel_time: Duration | None = user(
        None,
        gt=0,
        unset="until it leaves the aquifer",
        examples=["10000 days"],
        description="Longest time a particle is followed, at most the length of the run.",
    )
    retardation: float | None = user(
        None,
        ge=1,
        unit="-",
        unset="none, as 1",
        examples=[2.0],
        description="Factor that slows the particle down, for a solute that the rock holds back.",
    )
    water_table_gap: float = dev(
        1.0e-6,
        gt=0,
        lt=1,
        unit="-",
        description="Share of the water of the cell left above a particle released at the water "
        "table. Exactly there, a particle under a dry layer belongs to that layer and ends at once.",
    )

    @field_validator("direction", mode="before")
    @classmethod
    def _refuse_custom(cls, value: object) -> object:
        """MODPATH takes no release cells from `direction`."""
        if isinstance(value, str) and value.strip().lower() == "custom":
            raise ValueError(
                "direction = 'custom' gives MODPATH no starting location, so no particle would "
                "be released; write 'forward' or 'backward'"
            )
        return value

    @field_validator("bore_depth")
    @classmethod
    def _depths_are_positive(cls, value: list[float] | None) -> list[float] | None:
        """The depths of bore_depth are all above zero."""
        if value is not None and any(d <= 0.0 for d in value):
            raise ValueError("bore_depth holds depths under the ground in m, all above zero")
        return value


# --- the release and stop cells -----------------------------------------------------------


def wet_head(head_m: np.ndarray, botm: np.ndarray, sentinels: tuple[float, ...]) -> np.ndarray:
    """The head (nlay, n) of one saved time, m, NaN in the dry and the inactive cells.

    MODFLOW-NWT writes a sentinel in a dry cell or a head under its bottom, `botm` (nlay, n).

    Parameters
    ----------
    head_m : np.ndarray
        Saved head of one time, (nlay, n), in m. Set in `solvers.modflow_nwt.particles.build`.
    botm : np.ndarray
        Bottom of each cell, (nlay, n). From `Column.botm`.
    sentinels : tuple[float, ...]
        Head values that mark a dry or an inactive cell, `hnoflo` and `hdry` of the flow, from
        `[solver]`.

    Returns
    -------
    np.ndarray
        Head in m, NaN in the dry and the inactive cells.
    """
    head = np.asarray(head_m, dtype=float)
    dead = ~np.isfinite(head) | (head <= botm)
    for sentinel in sentinels:
        dead |= np.isclose(head, sentinel)
    return np.where(dead, np.nan, head)


def water_table(head: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """The water table (n,), m, and the layer that holds it: the topmost wet one.

    `head` is the head of `wet_head`. NaN and the last layer where the whole column is dry.

    Parameters
    ----------
    head : np.ndarray
        Head (nlay, n) in m, NaN where dry, from `solvers.modflow_nwt.particles.wet_head`.

    Returns
    -------
    table : np.ndarray
        Water table of each cell, (n,), in m, NaN where the column is dry.
    layer : np.ndarray
        Layer that holds it, the last one where the column is dry.
    """
    wet = np.isfinite(head)
    layer = np.where(wet.any(axis=0), np.argmax(wet, axis=0), head.shape[0] - 1)
    return head[layer, np.arange(head.shape[1])], layer


def drain_bed(model: Model) -> np.ndarray:
    """The elevation (n,) m of the highest drain of each cell, inf where there is none.

    Parameters
    ----------
    model : Model
        Model of the flow the particles follow.

    Returns
    -------
    np.ndarray
        Elevation of the highest drain of each cell, (n,), in m, inf where there is none.
    """
    bed = np.full(model.grid.n_cells, -np.inf)
    for boundary in model.boundaries:
        if isinstance(boundary, Drain):
            np.maximum.at(
                bed,
                np.asarray(boundary.cells, dtype=np.int64),
                np.asarray(boundary.elevation, dtype=float),
            )
    return np.where(np.isfinite(bed), bed, np.inf)


def seepage_cells(model: Model, watertable: np.ndarray) -> np.ndarray:
    """The cells whose water table reaches the drain bed (n,), the seepage mask of the flow.

    A drain sits at the middle of its band under the ground, so its elevation is the
    topography minus half the band depth: the rule of `budget.seepage_mask` with the drain
    bed as the topography and no band left.

    Parameters
    ----------
    model : Model
        Model of the flow the particles follow.
    watertable : np.ndarray
        Water table of each cell, (n,), in m, from `solvers.modflow_nwt.particles.water_table`.

    Returns
    -------
    np.ndarray
        True where the water table reaches the drain bed, (n,).
    """
    return seepage_mask(np.asarray(watertable, dtype=float), drain_bed(model), 0.0)


def release_mask(
    model: Model, options: Options, call: Call, watertable: np.ndarray, active: np.ndarray
) -> np.ndarray:
    """The release cells of `release` (n,), always inside the wet cells of the flow.

    `active` is the (n,) mask of the cells that hold water and whose ibound is above zero, so
    neither a dry cell nor a constant-head one is a release cell. A raster is read on the
    solver grid, row 0 north, and marks the release cells where it is above zero; its path
    is relative to the root of the call.

    Parameters
    ----------
    model : Model
        Model of the flow the particles follow.
    options : Options
        Options of the particles, from `[transport.<label>]`.
    call : Call
        Root, bounds and working folder of this run.
    watertable : np.ndarray
        Water table of each cell, (n,), in m, from `solvers.modflow_nwt.particles.water_table`.
    active : np.ndarray
        True on the cells that hold water and have an ibound above zero, (n,). Set in
        `solvers.modflow_nwt.particles.build`.

    Returns
    -------
    np.ndarray
        Release cells, (n,) bool.

    Raises
    ------
    SolverError
        When the raster is missing or has another shape than the grid, or no active cell is marked.
    """
    if options.release == "domain":
        mask = active
    elif options.release == "seepage_clip":
        mask = seepage_cells(model, watertable)
        catchment = catchment_cells(model.descent)
        if catchment is not None:
            mask = mask & catchment
    else:
        import rasterio

        path = Path(call.root) / options.release
        if not path.is_file():
            raise SolverError(
                f"release = '{options.release}' is no raster under {call.root}; "
                "write 'domain', 'seepage_clip', or the path of a raster",
                code="E405",
            )
        with rasterio.open(path) as src:
            values = np.asarray(src.read(1))
        nrow, ncol = model.grid.shape
        if values.shape != (nrow, ncol):
            raise SolverError(
                f"the release raster {path.name} has shape {values.shape} and the grid is "
                f"({nrow}, {ncol}); give a raster on the solver grid",
                code="E405",
            )
        mask = values.reshape(-1) > 0
    mask = mask & active
    if not mask.any():
        raise SolverError(
            f"release = '{options.release}' marks no active cell, so no particle "
            "would be released; widen the release zone",
            code="E405",
        )
    return mask


def stop_zone(ibound: np.ndarray, drain_out: np.ndarray, recharge: np.ndarray) -> np.ndarray:
    """The zone array (nlay, n): STOP_ZONE where a particle stops, 0 elsewhere.

    A particle stops in a constant-head cell, and in a cell whose drain outflow takes at
    least the recharge of the cell, so a seepage cell that drains its own recharge stops
    the particle and a weaker sink is passed. `drain_out` is the positive outflow (nlay, n)
    and `recharge` the recharge (nlay, n) of the flow, both m3/s per cell.

    Parameters
    ----------
    ibound : np.ndarray
        BAS6 flags of the flow, (nlay, n).
    drain_out : np.ndarray
        Outflow of the drains, (nlay, n), positive, in m3/s, from
        `solvers.modflow_nwt.particles.drain_and_recharge`.
    recharge : np.ndarray
        Recharge of each cell, (nlay, n), in m3/s, from
        `solvers.modflow_nwt.particles.drain_and_recharge`.

    Returns
    -------
    np.ndarray
        `STOP_ZONE` where a particle stops, 0 elsewhere, (nlay, n).
    """
    stops = (np.asarray(ibound) < 0) | ((drain_out >= recharge) & (drain_out > 0.0))
    return np.where(stops, STOP_ZONE, 0).astype(np.int32)


# --- the starting locations ----------------------------------------------------------------


def starting_locations(
    model: Model, options: Options, mask: np.ndarray, head: np.ndarray
) -> np.ndarray:
    """The release rows of the mask, one per cell and per subdivision, as LOC_DTYPE rows.

    `head` is the release head (nlay, n) of the flow, NaN where a cell is dry; the cells of
    the mask hold water. Without `bore_depth` the particles start in the topmost wet layer, at
    the water table forward and at `backward_height` of the water backward. MODPATH measures zloc in
    an unconfined cell from its bottom up to its head. With `bore_depth`, one row per depth
    under the ground, at the elevation ground minus the depth, or at the water table when it
    is lower. `cell_div` subdivides the cell in that many particles per horizontal axis, and
    `zloc_div` the water of the release layer the same way vertically.

    Parameters
    ----------
    model : Model
        Model of the flow the particles follow.
    options : Options
        Options of the particles, from `[transport.<label>]`.
    mask : np.ndarray
        Release cells, (n,) bool, from `solvers.modflow_nwt.particles.release_mask`.
    head : np.ndarray
        Release head (nlay, n) in m, NaN where dry, from `solvers.modflow_nwt.particles.wet_head`.

    Returns
    -------
    np.ndarray
        Release rows of type `LOC_DTYPE`.

    Raises
    ------
    SolverError
        When a depth of `bore_depth` lies below the bottom of the aquifer.
    """
    ncol = model.grid.shape[1]
    cells = np.nonzero(np.asarray(mask, dtype=bool))[0]
    head = np.asarray(head, dtype=float)[:, cells]
    table, table_layer = water_table(head)
    highest = 1.0 - options.water_table_gap
    if options.bore_depth is None:
        if options.zloc_div and options.cell_div > 1:
            zlocs = (np.arange(options.cell_div) + 0.5) / options.cell_div
        else:
            zlocs = np.array(
                [highest if options.direction == "forward" else options.backward_height]
            )
        k_cell = np.repeat(table_layer[None, :], zlocs.size, axis=0)  # (nz, ncell)
        z_cell = np.repeat(zlocs[:, None], cells.size, axis=1)
    else:
        ground = np.asarray(model.column.top, dtype=float)[cells]
        botm = np.asarray(model.column.botm, dtype=float)[:, cells]
        depths = np.asarray(options.bore_depth, dtype=float)
        wanted = ground[None, :] - depths[:, None]  # (nz, ncell)
        too_deep = (wanted < botm[-1]).any(axis=1)
        if too_deep.any():
            raise SolverError(
                f"bore_depth {depths[too_deep][0]} m lies below the bottom of the aquifer; "
                "release the particles within the ground",
                code="E405",
            )
        elevation = np.minimum(wanted, table)
        layers = np.arange(botm.shape[0])[:, None, None]
        # the topmost layer, from the one of the water table down, whose bottom is under the point
        holds = (botm[:, None, :] <= elevation[None]) & (layers >= table_layer)
        k_cell = np.argmax(holds, axis=0)
        floor = np.take_along_axis(botm, k_cell, axis=0)
        roof = np.vstack([ground[None, :], botm[:-1]])
        roof = np.minimum(np.take_along_axis(roof, k_cell, axis=0), table)
        z_cell = np.clip((elevation - floor) / (roof - floor), 0.0, highest)
    div = options.cell_div
    nz = z_cell.shape[0]
    per_cell = nz * div * div
    cell_row = np.repeat(np.arange(cells.size), per_cell)
    within = np.tile(np.arange(per_cell), cells.size)
    l_idx = within // (div * div)
    a_idx = (within % (div * div)) // div
    b_idx = within % div
    rows = np.empty(cells.size * per_cell, dtype=LOC_DTYPE)
    rows["k"] = k_cell[l_idx, cell_row]
    rows["i"] = cells[cell_row] // ncol
    rows["j"] = cells[cell_row] % ncol
    rows["xloc"] = (a_idx + 0.5) / div
    rows["yloc"] = (b_idx + 0.5) / div
    rows["zloc"] = z_cell[l_idx, cell_row]
    return rows


def select_rows(count: int, options: Options) -> np.ndarray:
    """The indices of the release rows to keep, in release order.

    `draw` draws that many rows without replacement from `draw_seed`, so a run
    repeats; `every` then keeps one row of every `every`.

    Parameters
    ----------
    count : int
        Number of release rows. Set in `solvers.modflow_nwt.particles.build`.
    options : Options
        Options of the particles, from `[transport.<label>]`.

    Returns
    -------
    np.ndarray
        Indices of the rows to keep, in release order.

    Raises
    ------
    SolverError
        When `draw` is not below the number of rows.
    """
    idx = np.arange(count)
    draw = options.draw
    if draw is not None:
        if draw >= count:
            raise SolverError(
                f"draw = {draw} but the release holds {count} particles; lower "
                "draw below the number of released particles",
                code="E405",
            )
        idx = np.random.default_rng(options.draw_seed).choice(count, size=draw, replace=False)
        idx.sort()
    if options.every is not None:
        idx = idx[:: options.every]
    return idx


# --- the grid, the time unit and the reference time of MODPATH -----------------------------


def grid_origin(grid) -> tuple[float, float]:
    """The lower-left corner (xmin, ymin) of the grid, which MODPATH counts x and y from.

    Parameters
    ----------
    grid : Grid
        Mesh of the Model. From `Model.grid`.

    Returns
    -------
    xmin : float
        West edge of the grid.
    ymin : float
        South edge of the grid.
    """
    vertices = np.asarray(grid.vertices, dtype=float)
    return float(vertices[:, 0].min()), float(vertices[:, 1].min())


def dis_time_unit_s(dis: Path) -> float:
    """Seconds of one time unit of the DIS file, from its ITMUNI, the fifth header token.

    Parameters
    ----------
    dis : Path
        DIS file of the flow. Set in `solvers.modflow_nwt.particles.build`.

    Returns
    -------
    float
        Seconds of one time unit of the file.

    Raises
    ------
    SolverError
        When the file declares no ITMUNI.
    """
    for line in dis.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        return DIS_ITMUNI_S[int(stripped.split()[4])]
    raise SolverError(
        f"{dis.name} declares no ITMUNI, so its time unit cannot be read", code="E405"
    )


def reference_time_s(model: Model, direction: str) -> float:
    """The MODPATH reference time in s: 0 forward, the end of the last period backward.

    A forward run releases its particles at the start of the flow and tracks them to its
    end; a backward run releases them at the end of the last stress period and tracks them
    back to where the water entered, tracking time counting from that reference.

    Parameters
    ----------
    model : Model
        Model of the flow the particles follow.
    direction : str
        "forward" or "backward".

    Returns
    -------
    float
        0 forward, the length of the run in s backward.
    """
    if direction == "forward":
        return 0.0
    return float(lengths(model.time).sum())


def drain_and_recharge(cbc: Path, nlay: int, n: int) -> tuple[np.ndarray, np.ndarray]:
    """The drain outflow and the recharge (nlay, n), means over the run, m3/s per cell.

    Both are positive. Each saved step counts for the time since the one before. A flow
    without the term gives zeros.

    Parameters
    ----------
    cbc : Path
        Cell budget file of the flow. Set in `solvers.modflow_nwt.particles.build`.
    nlay : int
        Number of layers. Set in `solvers.modflow_nwt.particles.build`.
    n : int
        Number of cells in a layer. Set in `solvers.modflow_nwt.particles.build`.

    Returns
    -------
    drain_out : np.ndarray
        Mean outflow of the drains, (nlay, n), positive, in m3/s.
    recharge : np.ndarray
        Mean recharge, (nlay, n), in m3/s.
    """
    import flopy

    drain_out, recharge = np.zeros(nlay * n), np.zeros((nlay, n))
    file = flopy.utils.CellBudgetFile(str(cbc), precision="single")
    try:
        names = {name.decode().strip() for name in file.get_unique_record_names()}
        times = np.asarray(file.get_times(), dtype=float)
        shares = np.diff(times, prepend=0.0) / times[-1]
        for time, share in zip(times, shares, strict=True):
            if "DRAINS" in names:
                for record in file.get_data(totim=time, text="DRAINS"):
                    nodes = np.asarray(record["node"], dtype=np.int64) - 1
                    np.add.at(drain_out, nodes, -share * record["q"])
            if "RECHARGE" in names:
                full = file.get_data(totim=time, text="RECHARGE", full3D=True)[0]
                recharge += share * np.asarray(full, dtype=float).reshape(nlay, n)
    finally:
        file.close()
    return drain_out.reshape(nlay, n), recharge


# --- the solver ----------------------------------------------------------------------------


def refuse_a_late_stop(model: Model, options: Options, label: str) -> None:
    """Refuse a stop_travel_time longer than the run, with which MODPATH follows no particle.

    Parameters
    ----------
    model : Model
        Model of the flow the particles follow.
    options : Options
        Options of the particles, from `[transport.<label>]`.
    label : str
        Name of the `[transport.<label>]` table, written in the refusal. Set in
        `solvers.modflow_nwt.particles.build`.

    Raises
    ------
    SolverError
        When `stop_travel_time` is longer than the run.
    """
    stop, end = options.stop_travel_time, float(lengths(model.time).sum())
    if stop is not None and stop > end:
        raise SolverError(
            f"[transport.{label}] stop_travel_time is longer than the run of {end:g} s, and MODPATH "
            "then follows no particle; make it shorter, or remove it",
            code="E405",
        )


def foresee(model: Model, options: Options, label: str = TRANSPORT) -> None:
    """Refuse, before the flow is solved, a run MODPATH can say nothing about.

    Parameters
    ----------
    model : Model
        Model of the flow the particles follow.
    options : Options
        Options of the particles, from `[transport.<label>]`.
    label : str, optional
        Name of the `[transport.<label>]` table, written in the refusals.

    Raises
    ------
    SolverError
        When there is no porosity, the stop time is longer than the run, or a forward run with
        drains has no recharge.
    """
    require_porosity(options.porosity, model, label)
    refuse_a_late_stop(model, options, label)
    drained = any(isinstance(boundary, Drain) for boundary in model.boundaries)
    dry = model.recharge is None or not np.any(model.recharge)
    if options.direction == "forward" and drained and dry:
        raise SolverError(
            "modpath stops a particle in a seepage cell whose drain takes at least the recharge "
            "of the cell, and this run has no recharge; set [model] recharge",
            code="E407",
        )


def build(model: Model, options: Options, call: Call, upstream=(), label: str | None = None) -> Sim:
    """Build the MODPATH 6 deck of the solved flow in a work folder, without running it.

    The files of the flow are brought into the work folder, the MODPATH inputs are written
    beside them, and the reference time is set: the start of the run forward, its end
    backward. `Sim.native` holds "name" and "sim_name" (the flow's), "mp" (the flopy Modpath6
    model), "exe", "origin" (the lower-left corner added to x and y), "dis_unit_s" (seconds of
    one DIS time unit), "ref_time" (the MODPATH reference time, in DIS units), "n_particles",
    then after the run "written" and "stdout".

    Parameters
    ----------
    model : Model
        Model of the flow the particles follow.
    options : Options
        Options of the particles, from `[transport.<label>]`.
    call : Call
        Root, bounds and working folder of this run.
    upstream : tuple, optional
        The Sim of the solved flow.
    label : str | None, optional
        Name of the `[transport.<label>]` table, the name of the particles in the store. None writes
        "particles".

    Returns
    -------
    Sim
        Sim of the tracking, in its work folder.

    Raises
    ------
    SolverError
        When the mesh is not regular, the files of the flow are missing or MODPATH cannot track this
        run.
    """
    import flopy

    refuse_a_late_stop(model, options, label or TRANSPORT)
    flow = upstream[0]
    forward = options.direction == "forward"
    if model.grid.engine != "regular" or model.grid.shape is None:
        raise SolverError(
            f"modpath reads the DIS grid of MODFLOW-NWT and this mesh engine is "
            f"'{model.grid.engine}': write [mesh] engine = \"regular\"",
            code="E407",
        )
    if flow.folder is None:
        raise SolverError(
            "modpath follows a flow that left no folder, so it has no head or budget to read; "
            "run the flow first",
            code="E407",
        )
    foresee(model, options)
    porosity = porosity_of(options.porosity, model, label or TRANSPORT)
    name = str(flow.native["name"])
    sim_name = str(flow.native["sim_name"])
    with work_folder(call, f"{name}_modpath") as folder:
        bring(sorted(Path(flow.folder).glob(f"{sim_name}.*")), folder)
        for extension in FLOW_FILES:
            if not (folder / f"{sim_name}{extension}").is_file():
                raise SolverError(
                    f"the transport reads {sim_name}{extension} of its flow, which is gone; set "
                    "[run] keep_solver_files = true",
                    code="E406",
                )
        mf = flopy.modflow.Modflow.load(
            f"{sim_name}.nam",
            model_ws=str(folder),
            version="mfnwt",
            check=False,
            verbose=False,
            exe_name=str(bin_dir() / binary_name("mfnwt")),
        )
        nrow, ncol = model.grid.shape
        nlay, n = np.asarray(model.column.botm).shape
        exe = bin_dir() / binary_name("mp6")
        mp = flopy.modpath.Modpath6(
            modelname=sim_name,
            model_ws=str(folder),
            exe_name=str(exe),
            modflowmodel=mf,
            head_file=f"{sim_name}.hds",
            budget_file=f"{sim_name}.cbc",
            dis_file=f"{sim_name}.dis",
            dis_unit=int(mf.dis.unit_number[0]),
            version="modpath",
            simfile_ext="mpsim",
            namefile_ext="mpnam",
        )
        mp.array_free_format = True
        sentinels = (
            float(flow.options.hnoflo),
            float(flow.options.hdry),
        )
        heads_file = flopy.utils.HeadFile(str(folder / f"{sim_name}.hds"))
        try:
            times = heads_file.get_times()
            if not times:
                raise SolverError(
                    f"the flow wrote no head in {folder}, so the release has no water table",
                    code="E406",
                )
            release = times[0] if forward else times[-1]
            saved = heads_file.get_data(totim=release).reshape(nlay, n)
        finally:
            heads_file.close()
        head = wet_head(saved, np.asarray(model.column.botm, dtype=float), sentinels)
        watertable, _ = water_table(head)
        ibound = np.asarray(mf.bas6.ibound.array).reshape(nlay, n)
        zone = 0
        if forward:
            terms = drain_and_recharge(folder / f"{sim_name}.cbc", nlay, n)
            zone = stop_zone(ibound, *terms).reshape(nlay, nrow, ncol)
        holds_water = (ibound > 0).any(axis=0) & np.isfinite(watertable)
        mask = release_mask(model, options, call, watertable, holds_water)
        rows = starting_locations(model, options, mask, head)
        rows = rows[select_rows(rows.size, options)]
        porosity = porosity.reshape(nlay, nrow, ncol)
        flopy.modpath.Modpath6Bas(
            mp,
            hnoflo=sentinels[0],
            hdry=sentinels[1],
            def_face_ct=len(TOP_FACE_TERMS),
            bud_label=list(TOP_FACE_TERMS),
            def_iface=[TOP_FACE] * len(TOP_FACE_TERMS),
            laytyp=mf.upw.laytyp.array,
            ibound=mf.bas6.ibound.array,
            prsity=porosity,
            prsityCB=porosity,  # the grid has no confining bed under a layer
            extension="mpbas",
            unitnumber=86,
        )
        track, stops = (1, 2) if forward else (2, 1)
        unit_s = dis_time_unit_s(folder / f"{sim_name}.dis")
        ref_time = reference_time_s(model, options.direction) / unit_s
        sinks, sources = (
            1 if way == "pass" else 2 for way in (options.weak_sinks, options.weak_sources)
        )
        past_the_run = 2 if options.extend_tracking else 1
        if options.stop_travel_time is not None:
            past_the_run = 3
        slows = 1 if options.retardation is None else 2
        # pathline output, the direction, the weak sinks and sources, a single reference time,
        # the end of the tracking, starting locations file, one record per time step, no budget
        # output, the zone array below or none, no retardation.
        simulation = flopy.modpath.Modpath6Sim(
            model=mp,
            option_flags=[2, track, sinks, sources, 1, past_the_run, 2, 1, 1, stops, slows, 1],
            stop_zone=STOP_ZONE,
            zone=zone,
            ref_time=ref_time,
            stop_time=(options.stop_travel_time or 0.0) / unit_s,
        )
        if options.retardation is not None:  # flopy writes an array and takes a number as it is
            for part in ("retard_fac", "retard_fcCB"):
                slowed = flopy.utils.Util3d(
                    mp, (nlay, nrow, ncol), np.float32, options.retardation, name=part, locat=86
                )
                setattr(simulation, part, slowed)
        locations = flopy.modpath.mp6sim.StartingLocationsFile(model=mp, inputstyle=1)
        data = locations.get_empty_starting_locations_data(npt=rows.size)
        data["k0"] = rows["k"]
        data["i0"] = rows["i"]
        data["j0"] = rows["j"]
        data["xloc0"] = rows["xloc"]
        data["yloc0"] = rows["yloc"]
        data["zloc0"] = rows["zloc"]
        data["label"] = [f"p{i + 1}" for i in range(rows.size)]
        locations.data = data
    native = {
        "name": name,
        "sim_name": sim_name,
        "label": label or "particles",
        "flow_options": upstream[0].options,
        "mp": mp,
        "exe": exe,
        "origin": grid_origin(model.grid),
        "dis_unit_s": unit_s,
        "ref_time": ref_time,
        "n_particles": int(rows.size),
    }
    return Sim(
        model=model, options=options, call=call, solver=__name__, native=native, folder=folder
    )


def run(sim: Sim, on_step=None) -> Sim:
    """Write the MODPATH inputs once, run `mp6` in the work folder, and keep its output.

    Parameters
    ----------
    sim : Sim
        Built tracking, from `solvers.modflow_nwt.particles.build`.
    on_step : Callable | None, optional
        Not used.

    Returns
    -------
    Sim
        The same Sim, once solved.
    """
    native = sim.native
    if not native.get("written"):
        native["mp"].write_input()
        native["written"] = True
    native["stdout"] = execute(
        [native["exe"], f"{native['sim_name']}.mpsim"],
        sim.folder,
        sim.call,
        time_limit(native["flow_options"], sim.call),
        "MODPATH 6",
    )
    return sim


def read(sim: Sim, store, keep: frozenset[str] | None = None) -> None:
    """Store the tracks of the pathline file in `tables/particle_tracks.parquet` (times in s).

    Parameters
    ----------
    sim : Sim
        Solved tracking, from `solvers.modflow_nwt.particles.run`.
    store : Store
        Store of the run that receives the tracks.
    keep : frozenset[str] | None, optional
        Names of the outputs to keep, None for all. Nothing is read when it has no
        `particle_tracks`.

    Raises
    ------
    SolverError
        When there is no pathline file or it holds no particle.
    """
    import flopy

    native = sim.native
    written = set(WRITES) if keep is None else keep
    if "particle_tracks" not in written:
        return
    pathline = sim.folder / f"{native['sim_name']}.mppth"
    if not pathline.is_file():
        raise SolverError(
            f"MODPATH 6 wrote no pathline file in {sim.folder}, read MPATH6.LOG there",
            code="E406",
        )
    particles = flopy.utils.PathlineFile(str(pathline)).get_alldata()
    if not particles:
        raise SolverError(f"the pathline file {pathline.name} holds no particle", code="E406")
    x0, y0 = native["origin"]
    to_seconds = native["dis_unit_s"]
    ids = np.concatenate(
        [np.full(len(part), part["particleid"][0], dtype=np.int64) for part in particles]
    )
    columns = {
        "x": np.concatenate([part["x"] for part in particles]) + x0,
        "y": np.concatenate([part["y"] for part in particles]) + y0,
        "z": np.concatenate([part["z"] for part in particles]),
        "time": np.concatenate([part["time"] for part in particles]) * to_seconds,
    }
    write_tracks(
        store, tracks_of(ids, columns), transport_name=str(sim.native.get("label", TRANSPORT))
    )
