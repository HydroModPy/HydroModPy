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
from hydromodpy.model.streams import feeding_reaches

KINDS = ("lake", "reach", "drain")
"""The kinds a transfer connects; the solver names its packages after them."""

MOVER_RULES = ("FACTOR", "UPTO", "EXCESS", "THRESHOLD")
"""The transfer rules: FACTOR takes a share, UPTO caps, EXCESS takes the part above, THRESHOLD all-or-nothing."""


@dataclass(frozen=True)
class Transfer:
    """One transfer: from a feature of `from_kind` to a feature of `to_kind`, 0-based ids."""

    from_kind: str
    from_id: int
    to_kind: str
    to_id: int
    rule: str = "FACTOR"
    value: float = 1.0


def _checked(transfer: Transfer, *, location: str) -> Transfer:
    """The transfer with its rule uppercased and validated, its value validated."""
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


def outlet_transfers(outlets: Sequence, *, location: str = "") -> tuple[Transfer, ...]:
    """The mover rows of the lake outlets, from plain tuples.

    Each tuple is (outlet id, receiver kind, receiver id, rule, value) of one lake, in the
    outlet order of that lake; the source is the lake itself.
    """
    return tuple(
        _checked(
            Transfer("lake", int(o[0]), str(o[1]), int(o[2]), str(o[3]), float(o[4])),
            location=location,
        )
        for o in outlets
    )


def dam_foot_reach(lake_id: str, number: int, foot: int | None, networks: Sequence) -> int:
    """The 0-based reach on the dam foot cell `foot` of a lake, which takes its spillway water.

    `number` is the 1-based number of the lake. The nearest reach is never a guess for a
    missing one, because it can be a tributary of the lake. A reach whose water comes back
    to the same lake is refused, the overflow would circulate around the loop.
    """
    where = f"flow.sinks_sources.lakes.{lake_id} outlet mover to_downstream_reach"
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
            if network.terminal[here] and network.terminal_lake[here] == number:
                raise ConfigError(
                    f"{where} finds reach {reach + 1}, whose water flows back to the lake; "
                    "give the point under the dam with mover.discharge_xy",
                    code="E101",
                )
            below.extend(int(i) for i in network.downstream_of(here))
        return reach
    raise ConfigError(
        f"{where} finds no reach on the dam foot (cell {foot}); set rectify_on_mesh = true on "
        "the stream network to draw one, or name the reach with mover.reach",
        code="E101",
    )


def sfr_to_lake_transfers(
    *,
    reach_cell: np.ndarray,
    terminal: np.ndarray,
    terminal_lake: np.ndarray,
    has_downstream: np.ndarray,
    centroids: np.ndarray,
    lake_cells_by_number: dict[int, Sequence[int]],
    outlet_xy: tuple[float, float] | None,
    outflow_to_lake: int | None,
    rule: str,
    value: float,
    feeder_snap_m: float,
    keepout_m: float,
    location: str,
) -> list[Transfer]:
    """The stream-to-lake transfers of one network, from plain reach arrays.

    Every shoreline-terminal reach hands its outflow to its own lake; a bare dead end within
    `feeder_snap_m` of a shoreline snaps to the nearest lake cell; a terminal closer than
    `keepout_m` to the model outlet is the below-dam discharge reach and stays out.
    """
    reach_cell = np.asarray(reach_cell, dtype=np.int64)
    terminal = np.asarray(terminal, dtype=bool)
    terminal_lake = np.asarray(terminal_lake, dtype=np.int64)
    has_downstream = np.asarray(has_downstream, dtype=bool)
    n = reach_cell.size
    lake_points = [(int(c), int(num)) for num, cells in lake_cells_by_number.items() for c in cells]
    lake_xy = (
        np.asarray([centroids[c] for c, _ in lake_points], dtype=float) if lake_points else None
    )
    if not terminal.any() and outflow_to_lake is None:
        return []
    terminals = feeding_reaches(terminal, has_downstream, location=location)
    mvrtype = str(rule).strip().upper()

    def near_outlet(cell: int) -> bool:
        if outlet_xy is None or cell < 0:
            return False
        here = centroids[cell]
        return float(np.hypot(here[0] - outlet_xy[0], here[1] - outlet_xy[1])) < keepout_m

    records: list[Transfer] = []
    if terminal.any() and lake_xy is not None:
        for i in range(n):
            if has_downstream[i] or terminal[i] or reach_cell[i] < 0:
                continue
            here = centroids[reach_cell[i]]
            d2 = ((lake_xy - here) ** 2).sum(axis=1)
            nearest = int(np.argmin(d2))
            if float(d2[nearest]) ** 0.5 > feeder_snap_m:
                continue
            if near_outlet(reach_cell[i]):
                continue
            records.append(Transfer("reach", i, "lake", lake_points[nearest][1], mvrtype, value))
    for i in terminals:
        if near_outlet(reach_cell[i]):
            continue
        tagged = int(terminal_lake[i])
        receiver = tagged if tagged > 0 else outflow_to_lake
        if receiver is None:
            continue
        records.append(Transfer("reach", i, "lake", receiver - 1, mvrtype, value))
    return [_checked(record, location=location) for record in records]


def drainage_transfers(
    drn_cells: np.ndarray,
    receiver: np.ndarray,
    constant_head: np.ndarray,
    basin: np.ndarray,
    face_adjacency: Sequence[set[int]],
    mesh_top: np.ndarray,
    reach_cell_to_ifno: dict[int, int],
    lake_cell_to_number: dict[int, int],
) -> list[Transfer]:
    """Route every basin drain cell to the first reach or lake cell its descent meets.

    `drn_cells` are the cells of the period-0 drain rows, in row order: the source id is
    the row index, so the drain rows must be static. A chain that leaves the model first
    keeps a plain drain. On a quad mesh the descent steps diagonally, so when both cells
    flanking a step are reach cells the walk ends on the lower one on the mesh top.
    """
    drn_cells = np.asarray(drn_cells, dtype=np.int64)
    stopping = np.where(
        np.asarray(constant_head, dtype=bool), -1, np.asarray(receiver, dtype=np.int64)
    )
    lake_cell_to_number = {int(k): int(v) for k, v in lake_cell_to_number.items()}
    if not reach_cell_to_ifno and not lake_cell_to_number:
        return []
    keep = np.flatnonzero(np.asarray(basin, dtype=bool)[drn_cells])
    top = np.asarray(mesh_top, dtype=float).reshape(-1)

    def crossed_reach(cell: int, nxt: int) -> int | None:
        if nxt in face_adjacency[cell]:
            return None
        flanks = face_adjacency[cell] & face_adjacency[nxt]
        if len(flanks) < 2 or not all(flank in reach_cell_to_ifno for flank in flanks):
            return None
        return min(flanks, key=lambda flank: (float(top[flank]), flank))

    target_of: dict[int, tuple[str, int] | None] = {}

    def descent_target(start: int) -> tuple[str, int] | None:
        path: list[int] = []
        seen: set[int] = set()
        cell = start
        result: tuple[str, int] | None = None
        while True:
            if cell in target_of:
                result = target_of[cell]
                break
            if cell in lake_cell_to_number:
                result = ("lake", lake_cell_to_number[cell])
                break
            if cell in reach_cell_to_ifno:
                result = ("reach", reach_cell_to_ifno[cell])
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
            if nxt not in reach_cell_to_ifno and nxt not in lake_cell_to_number:
                flank = crossed_reach(cell, nxt)
                if flank is not None:
                    result = ("reach", reach_cell_to_ifno[flank])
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


def check_transfers(
    transfers: Sequence[Transfer],
    *,
    n_reaches: int | None = None,
    n_lakes: int | None = None,
    location: str = "",
) -> None:
    """Refuse a transfer whose receiver feature is not built."""
    for transfer in transfers:
        if (
            transfer.to_kind == "reach"
            and n_reaches is not None
            and not 0 <= transfer.to_id < n_reaches
        ):
            raise ConfigError(
                f"{location} transfer {transfer.from_kind} {transfer.from_id + 1} -> reach "
                f"{transfer.to_id + 1} (1-based) names no reach: the model builds {n_reaches} "
                "reach(es). Check the outlet mover of the lake and that the stream network "
                "is active.",
                code="E101",
            )
        if transfer.to_kind == "lake" and n_lakes is not None and not 0 <= transfer.to_id < n_lakes:
            raise ConfigError(
                f"{location} transfer {transfer.from_kind} {transfer.from_id + 1} -> lake "
                f"{transfer.to_id + 1} (1-based) names no lake: the model builds {n_lakes} "
                "lake(s). Check outflow_to_lake and the outlet mover of the lake.",
                code="E101",
            )
