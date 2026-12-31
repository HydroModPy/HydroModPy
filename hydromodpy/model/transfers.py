"""Transfers between the features of a model: lake outlets, stream-to-lake, drainage routing.

A `Transfer` is one row from a feature of one kind to a feature of another kind, with a rule
and a value. Kinds are plain (`lake`, `reach`, `drain`); the solver maps them to its own
package names. The functions take plain arrays and tuples, and the stream networks.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace

import numpy as np

from hydromodpy.errors import ConfigError
from hydromodpy.events import warn
from hydromodpy.model.streams import feeding_reaches

# %% constants
KINDS = ("lake", "reach", "drain")
"""The kinds a transfer connects; the solver names its packages after them."""

MOVER_RULES = ("FACTOR", "UPTO", "EXCESS", "THRESHOLD")
"""The transfer rules: FACTOR takes a share, UPTO caps, EXCESS takes the part above, THRESHOLD all-or-nothing."""


# %% one transfer
@dataclass(frozen=True)
class Transfer:
    """One transfer: from a feature of `from_kind` to a feature of `to_kind`, counted from 0.

    A lake gives its water by an outlet, so `from_id` is then the number of the outlet over all
    the lakes (`Outlet.index`). `to_id` is the lake, or the reach.

    Parameters
    ----------
    from_kind : str
        Kind of the feature that gives the water: lake, reach or drain.
    from_id : int
        Number of this feature, from 0. For a drain it is the row of the drain.
    to_kind : str
        Kind of the feature that receives the water: lake or reach.
    to_id : int
        Number of the receiving lake or reach, from 0.
    rule : str, optional
        Transfer rule: FACTOR takes a share, UPTO caps, EXCESS takes the part above, THRESHOLD is
        all-or-nothing.
    value : float, optional
        Number read by the rule, zero or positive.
    """

    from_kind: str
    from_id: int
    to_kind: str
    to_id: int
    rule: str = "FACTOR"
    value: float = 1.0


def _checked(transfer: Transfer, *, location: str) -> Transfer:
    """The transfer with its rule uppercased and validated, its value validated.

    Parameters
    ----------
    transfer : Transfer
        Transfer to validate. Set in `model.transfers.outlet_transfers` or
        `model.transfers.stream_to_lake_transfers`.
    location : str
        Name of the section the transfer comes from. Set in `model.model.lakes_to_streams_and_lakes`
        or `model.model.streams_to_lakes`.

    Returns
    -------
    Transfer
        Copy with the rule in upper case and the value as a float.

    Raises
    ------
    ConfigError
        When the rule is unknown or the value is negative.
    """
    rule = str(transfer.rule).strip().upper()
    if rule not in MOVER_RULES:
        raise ConfigError(
            f"Transfer {transfer.from_kind} {transfer.from_id} -> {transfer.to_kind} "
            f"{transfer.to_id} rule must be one of {', '.join(MOVER_RULES)}; got {transfer.rule!r}.",
            code="E101",
        )
    value = float(transfer.value)
    if value < 0.0:
        raise ConfigError(
            f"Transfer {transfer.from_kind} {transfer.from_id} -> {transfer.to_kind} "
            f"{transfer.to_id} value must be >= 0, got {value}.",
            code="E101",
        )
    return replace(transfer, rule=rule, value=value)


# %% the sources of transfers
def outlet_transfers(outlets: Sequence, *, location: str = "") -> tuple[Transfer, ...]:
    """The mover rows of the lake outlets, from plain tuples.

    Each tuple is (outlet id, receiver kind, receiver id, rule, value) of one lake, in the
    outlet order of that lake.

    Parameters
    ----------
    outlets : Sequence
        One tuple per outlet: (outlet id, receiver kind, receiver id, rule, value). Set in
        `model.model.lakes_to_streams_and_lakes`.
    location : str, optional
        Name of the section of the outlets. Set in `model.model.lakes_to_streams_and_lakes`.

    Returns
    -------
    tuple[Transfer, ...]
        Checked transfers from the lake outlets, in the order of `outlets`.
    """
    return tuple(
        _checked(
            Transfer("lake", int(o[0]), str(o[1]), int(o[2]), str(o[3]), float(o[4])),
            location=location,
        )
        for o in outlets
    )


def dam_foot_reach(lake_id: str, lake: int, foot: int | None, networks: Sequence) -> int:
    """The reach on the dam foot cell `foot` of a lake, which takes its spillway water.

    `lake` is the place of the lake in `[model.lakes]`, from 0. The nearest reach is never a
    guess for a missing one, because it can be a tributary of the lake. A reach whose water
    comes back to the same lake is refused, the overflow would circulate around the loop.

    Parameters
    ----------
    lake_id : str
        Name of the lake in `[model.lakes]`. Set in `model.model.lakes_to_streams_and_lakes`.
    lake : int
        Place of the lake in `[model.lakes]`, from 0. Set in
        `model.model.lakes_to_streams_and_lakes`.
    foot : int | None
        Cell under the dam of the lake, None when there is none. Set in
        `model.model.lakes_to_streams_and_lakes`.
    networks : Sequence
        Stream networks on the mesh (`model.streams.ReachNetwork`). Set in `model.model.build`.

    Returns
    -------
    int
        Number of the reach on the dam foot cell, from 0, within its network.

    Raises
    ------
    ConfigError
        When no reach is on the cell, or its water flows back to the lake.
    """
    where = f"model.lakes.{lake_id} outlet mover downstream_reach"
    for network in networks:
        on_foot = np.flatnonzero(network.cell == foot) if foot is not None else []
        if not len(on_foot):
            continue
        reach = int(on_foot[0])
        seen, below = set(), [reach]
        while below:
            here = below.pop()
            if here in seen:
                continue
            seen.add(here)
            if network.terminal[here] and network.terminal_lake[here] == lake:
                raise ConfigError(
                    f"{where} finds reach {reach + 1}, whose water flows back to the lake; "
                    "give the point under the dam with mover.discharge_at",
                    code="E101",
                )
            below.extend(int(i) for i in network.downstream_of(here))
        return reach
    raise ConfigError(
        f"{where} finds no reach on the dam foot (cell {foot}); set rectify_on_mesh = true on "
        "the stream network to draw one, or name the reach with mover.reach",
        code="E101",
    )


def stream_to_lake_transfers(
    *,
    reach_cell: np.ndarray,
    terminal: np.ndarray,
    terminal_lake: np.ndarray,
    has_downstream: np.ndarray,
    centroids: np.ndarray,
    lake_cells: Sequence[Sequence[int]],
    outlet_xy: tuple[float, float] | None,
    outflow_to_lake: int | None,
    rule: str,
    value: float,
    feeder_snap_m: float,
    keepout_m: float,
    near_miss: float,
    location: str,
) -> list[Transfer]:
    """The stream-to-lake transfers of one network, from plain reach arrays.

    Every shoreline-terminal reach hands its outflow to its own lake; a bare dead end within
    `feeder_snap_m` of a shoreline snaps to the nearest lake cell; a terminal closer than
    `keepout_m` to the model outlet is the below-dam discharge reach and stays out.
    `terminal_lake` and `outflow_to_lake` count the lakes from 0, in the order of `lake_cells`.

    Parameters
    ----------
    reach_cell : np.ndarray
        Cell of each reach, -1 without a cell, from `ReachNetwork.cell`.
    terminal : np.ndarray
        True for each reach that ends on a lake shore, from `ReachNetwork.terminal`.
    terminal_lake : np.ndarray
        Lake in which each reach ends, from 0 in the order of `lake_cells`, -1 when none, from
        `ReachNetwork.terminal_lake`.
    has_downstream : np.ndarray
        True for each reach that has a downstream reach, from `ReachNetwork.down_ptr`.
    centroids : np.ndarray
        Centre (x, y) of each cell in m, from `Grid.centres`.
    lake_cells : Sequence[Sequence[int]]
        Cells of each lake. Set in `model.model.streams_to_lakes`.
    outlet_xy : tuple[float, float] | None
        Outlet (x, y) of the model in m, None when there is none, from `Site.outlet`.
    outflow_to_lake : int | None
        Lake that receives a feeding reach without a tagged lake, from 0, None when none is named.
        Set in `model.model.streams_to_lakes`.
    rule : str
        Transfer rule, from `[model.streams]`.
    value : float
        Number read by the rule, from `[model.streams]`.
    feeder_snap_m : float
        Largest distance in m from a dead end to a lake cell for it to feed this lake, from
        `[model.streams]`.
    keepout_m : float
        Distance to the outlet in m under which a reach is left out, from `[model.streams]`.
    near_miss : float
        Multiple of `feeder_snap_m` within which a dead end that feeds no lake is said, from
        `[model.streams]`.
    location : str
        Name of the section of the network. Set in `model.model.streams_to_lakes`.

    Returns
    -------
    list[Transfer]
        Checked transfers from reaches to lakes.
    """
    reach_cell = np.asarray(reach_cell, dtype=np.int64)
    terminal = np.asarray(terminal, dtype=bool)
    terminal_lake = np.asarray(terminal_lake, dtype=np.int64)
    has_downstream = np.asarray(has_downstream, dtype=bool)
    n = reach_cell.size
    lake_points = [(int(c), lake) for lake, cells in enumerate(lake_cells) for c in cells]
    lake_xy = (
        np.asarray([centroids[c] for c, _ in lake_points], dtype=float) if lake_points else None
    )
    if not terminal.any() and outflow_to_lake is None:
        return []
    terminals = feeding_reaches(terminal, has_downstream, location=location)
    mvrtype = str(rule).strip().upper()

    def near_outlet(cell: int) -> bool:
        """Test whether a cell is closer to the model outlet than the keepout distance.

        Parameters
        ----------
        cell : int
            Cell of a reach, -1 without a cell. Set in `model.transfers.stream_to_lake_transfers`.

        Returns
        -------
        bool
            True when the cell is closer, False without an outlet or a cell.
        """
        if outlet_xy is None or cell < 0:
            return False
        here = centroids[cell]
        return float(np.hypot(here[0] - outlet_xy[0], here[1] - outlet_xy[1])) < keepout_m

    records: list[Transfer] = []
    short: list[float] = []
    if terminal.any() and lake_xy is not None:
        for i in range(n):
            if has_downstream[i] or terminal[i] or reach_cell[i] < 0:
                continue
            here = centroids[reach_cell[i]]
            d2 = ((lake_xy - here) ** 2).sum(axis=1)
            nearest = int(np.argmin(d2))
            if near_outlet(reach_cell[i]):
                continue
            distance = float(d2[nearest]) ** 0.5
            if distance > feeder_snap_m:
                if distance <= near_miss * feeder_snap_m:
                    short.append(distance)
                continue
            records.append(Transfer("reach", i, "lake", lake_points[nearest][1], mvrtype, value))
    if short:
        warn(
            f"{location}: {len(short)} reach(es) end a little before a lake, the nearest at "
            f"{min(short):.0f} m, further than lake_feeder_snap = {feeder_snap_m:g} m, so their "
            "water leaves the model. Raise lake_feeder_snap if they feed the lake"
        )
    lost = 0
    for i in terminals:
        if near_outlet(reach_cell[i]):
            continue
        tagged = int(terminal_lake[i])
        receiver = tagged if tagged >= 0 else outflow_to_lake
        if receiver is None:
            lost += 1
            continue
        records.append(Transfer("reach", i, "lake", receiver, mvrtype, value))
    if lost:
        warn(
            f"{location}: {lost} reach(es) end in a lake that is not named, so their water leaves "
            "the model. Write outflow_to_lake"
        )
    return [_checked(record, location=location) for record in records]


def drainage_transfers(
    drn_cells: np.ndarray,
    receiver: np.ndarray,
    constant_head: np.ndarray,
    basin: np.ndarray,
    face_adjacency: Sequence[set[int]],
    mesh_top: np.ndarray,
    reach_of_cell: dict[int, int],
    lake_of_cell: dict[int, int],
) -> list[Transfer]:
    """Route every basin drain cell to the first reach or lake cell its descent meets.

    Outside the basin only the drain of a cell that holds a reach is routed, to that reach. Left out,
    it would take from the model the water the bed of the reach gives back.

    `drn_cells` are the cells of the period-0 drain rows, in row order: the source id is
    the row index, so the drain rows must be static. A chain that leaves the model first
    keeps a plain drain. On a quad mesh the descent steps diagonally, so when both cells
    flanking a step are reach cells the walk ends on the lower one on the mesh top.

    Parameters
    ----------
    drn_cells : np.ndarray
        Cell of each period-0 drain row, in row order. From `Drain.cells`.
    receiver : np.ndarray
        Downstream cell of each cell, -1 at an outlet, from `Descent.stopping_receiver`.
    constant_head : np.ndarray
        True on each cell with a fixed head, where the descent stops. Set in `model.model.build`.
    basin : np.ndarray
        True on the cells of the basin of the outlet. Set in `model.model.build`.
    face_adjacency : Sequence[set[int]]
        Set of neighbour cells of each cell. Set in `model.model.drains_to_streams_and_lakes`.
    mesh_top : np.ndarray
        Top elevation of each cell, in m, from `Column.top`.
    reach_of_cell : dict[int, int]
        Reach number of each cell that holds a reach. Set in
        `model.model.drains_to_streams_and_lakes`.
    lake_of_cell : dict[int, int]
        Lake number of each lake cell. From `LakesOnMesh.lake_of_cell`.

    Returns
    -------
    list[Transfer]
        One transfer per routed drain, from the drain row to a reach or a lake.
    """
    drn_cells = np.asarray(drn_cells, dtype=np.int64)
    stopping = np.where(
        np.asarray(constant_head, dtype=bool), -1, np.asarray(receiver, dtype=np.int64)
    )
    lake_of_cell = {int(k): int(v) for k, v in lake_of_cell.items()}
    if not reach_of_cell and not lake_of_cell:
        return []
    on_reach = np.isin(drn_cells, list(reach_of_cell))
    keep = np.flatnonzero(np.asarray(basin, dtype=bool)[drn_cells] | on_reach)
    top = np.asarray(mesh_top, dtype=float).reshape(-1)

    def crossed_reach(cell: int, nxt: int) -> int | None:
        """Find the reach cell that a diagonal step of the descent crosses.

        Parameters
        ----------
        cell : int
            Cell the step leaves. Set in `model.transfers.drainage_transfers.descent_target`.
        nxt : int
            Cell the step reaches.

        Returns
        -------
        int | None
            Lower of the two flanking reach cells on the mesh top, None for a step through a face or
            without two such cells.
        """
        if nxt in face_adjacency[cell]:
            return None
        flanks = face_adjacency[cell] & face_adjacency[nxt]
        if len(flanks) < 2 or not all(flank in reach_of_cell for flank in flanks):
            return None
        return min(flanks, key=lambda flank: (float(top[flank]), flank))

    target_of: dict[int, tuple[str, int] | None] = {}

    def descent_target(start: int) -> tuple[str, int] | None:
        """Follow the descent from a cell to the first lake or reach.

        Parameters
        ----------
        start : int
            Cell where the descent starts. Set in `model.transfers.drainage_transfers`.

        Returns
        -------
        tuple[str, int] | None
            Kind and number of the lake or reach met, None when the chain leaves the model first.

        Raises
        ------
        ConfigError
            When the descent loops.
        """
        path: list[int] = []
        seen: set[int] = set()
        cell = start
        result: tuple[str, int] | None = None
        while True:
            if cell in target_of:
                result = target_of[cell]
                break
            if cell in lake_of_cell:
                result = ("lake", lake_of_cell[cell])
                break
            if cell in reach_of_cell:
                result = ("reach", reach_of_cell[cell])
                break
            if cell in seen:
                raise ConfigError(
                    f"The descent cycles at cell {cell}: the receiver graph must be acyclic.",
                    code="E101",
                )
            seen.add(cell)
            path.append(cell)
            nxt = int(stopping[cell])
            if nxt < 0:
                break
            if nxt not in reach_of_cell and nxt not in lake_of_cell:
                flank = crossed_reach(cell, nxt)
                if flank is not None:
                    result = ("reach", reach_of_cell[flank])
                    break
            cell = nxt
        for visited in path:
            target_of[visited] = result
        return result

    records: list[Transfer] = []
    for boundary_index in keep.tolist():
        target = descent_target(int(drn_cells[boundary_index]))
        if target is None:
            continue
        kind, target_id = target
        records.append(Transfer("drain", int(boundary_index), kind, int(target_id), "FACTOR", 1.0))
    return records


# %% checks
def check_transfers(
    transfers: Sequence[Transfer],
    *,
    n_reaches: int,
    n_lakes: int,
    location: str = "",
) -> None:
    """Refuse a transfer whose receiver feature is not built.

    Parameters
    ----------
    transfers : Sequence[Transfer]
        Transfers of the model. Set in `model.model.build`.
    n_reaches : int
        Number of reaches the model builds, all networks together. Set in `model.model.build`.
    n_lakes : int
        Number of lakes the model builds. Set in `model.model.build`.
    location : str, optional
        Name placed at the start of the refusal.

    Raises
    ------
    ConfigError
        When a transfer names a reach or a lake that is not built.
    """
    for transfer in transfers:
        if transfer.to_kind == "reach" and not 0 <= transfer.to_id < n_reaches:
            raise ConfigError(
                f"{location} transfer {transfer.from_kind} {transfer.from_id + 1} -> reach "
                f"{transfer.to_id + 1} (1-based) names no reach: the model builds {n_reaches} "
                "reach(es). Check the outlet mover of the lake and that the stream network "
                "is active.",
                code="E101",
            )
        if transfer.to_kind == "lake" and not 0 <= transfer.to_id < n_lakes:
            raise ConfigError(
                f"{location} transfer {transfer.from_kind} {transfer.from_id + 1} -> lake "
                f"{transfer.to_id + 1} (1-based) names no lake: the model builds {n_lakes} "
                "lake(s). Check outflow_to_lake and the outlet mover of the lake.",
                code="E101",
            )
