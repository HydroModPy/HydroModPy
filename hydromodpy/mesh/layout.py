"""What a run stores of its mesh: the UGRID arrays of the `mesh/` group and two family tables.

`ugrid(grid)` gives the arrays of the `mesh/` group with their attributes
(`ugrid_attrs`). The line families are kept as two int32 bit fields, one per cell
(`Grid.family`) and one per mesh edge (the face rows). The two family tables of the run
come from `face_family_rows` and `cell_family_rows`.
"""

from __future__ import annotations

import re

import numpy as np

from hydromodpy.errors import MeshError
from hydromodpy.grid import Grid, edge_ids, geometry

# %% constants
MAX_FAMILIES = 31
"""Bits an int32 field holds without touching the sign."""

DIMENSIONS = {
    "vertices": ("node", "node_coordinate"),
    "node_x": ("node",),
    "node_y": ("node",),
    "face_node_connectivity": ("face", "max_face_nodes"),
    "face_x": ("face",),
    "face_y": ("face",),
    "face_family": ("face",),
    "face_zone": ("face",),
    "edge_node_connectivity": ("edge", "two"),
    "edge_face_connectivity": ("edge", "two"),
    "edge_family": ("edge",),
    "topology": (),
    "crs": (),
}
"""Dimension names of each array of `ugrid`."""

_NOT_CF_NAME = re.compile(r"[^A-Za-z0-9_.+@-]")
_AXIS_NAMES = {"x": "projection_x_coordinate", "y": "projection_y_coordinate"}


# %% family names and bits
def cell_family_names(grid: Grid) -> tuple[str, ...]:
    """Family names of the cell bit field: chain families first, then face families.

    A name met twice owns one bit.

    Parameters
    ----------
    grid : Grid
        Mesh of the run. From `Prepared.model`.

    Returns
    -------
    tuple[str, ...]
        Names in the order of the bits.
    """
    names = {c.family: None for c in grid.chains}
    if grid.faces is not None:
        names.update(dict.fromkeys(grid.faces.names))
    return _checked(tuple(names))


def edge_family_names(grid: Grid) -> tuple[str, ...]:
    """Family names of the edge bit field: the names of the face table.

    Parameters
    ----------
    grid : Grid
        Mesh of the run. From `Prepared.model`.

    Returns
    -------
    tuple[str, ...]
        Names in the order of the bits.
    """
    return () if grid.faces is None else _checked(grid.faces.names)


def _checked(names: tuple[str, ...]) -> tuple[str, ...]:
    """Refuse more family names than a bit field holds.

    Parameters
    ----------
    names : tuple[str, ...]
        Family names.

    Returns
    -------
    tuple[str, ...]
        Same names.

    Raises
    ------
    MeshError
        When there are more than `MAX_FAMILIES` names.
    """
    if len(names) > MAX_FAMILIES:
        raise MeshError(
            f"a mesh holds at most {MAX_FAMILIES} families in a bit field, got {len(names)}: "
            f"{list(names)}, merge some of them"
        )
    return names


def _cell_family_bits(grid: Grid) -> np.ndarray:
    """The int32 family bit field of every cell.

    Parameters
    ----------
    grid : Grid
        Mesh of the run. From `Prepared.model`.

    Returns
    -------
    np.ndarray
        Bit field of each cell, int32.
    """
    bits = np.zeros(grid.n_cells, dtype=np.int32)
    for k, name in enumerate(cell_family_names(grid)):
        bits[grid.family(name)] |= np.int32(1 << k)
    return bits


def face_row_edges(grid: Grid) -> np.ndarray:
    """For every row of the face table, the rank of its mesh edge (index in `edge_nodes`).

    Parameters
    ----------
    grid : Grid
        Mesh of the run. From `Prepared.model`.

    Returns
    -------
    np.ndarray
        Edge index of each face row.

    Raises
    ------
    MeshError
        When a face row joins nodes that are not a mesh edge.
    """
    table = grid.faces
    if table is None or table.family.size == 0:
        return np.empty(0, dtype=np.int64)
    rank = edge_ids(grid, table.node_a, table.node_b)
    missing = rank < 0
    if missing.any():
        row = int(np.flatnonzero(missing)[0])
        raise MeshError(
            f"face row {row} ('{table.names[int(table.family[row])]}') joins nodes "
            f"({int(table.node_a[row])}, {int(table.node_b[row])}), which are not an edge of "
            "the mesh: give the engine a family line that follows the mesh edges"
        )
    return rank


def _edge_family_bits(grid: Grid) -> np.ndarray:
    """The int32 family bit field of every mesh edge.

    Parameters
    ----------
    grid : Grid
        Mesh of the run. From `Prepared.model`.

    Returns
    -------
    np.ndarray
        Bit field of each edge, int32.
    """
    bits = np.zeros(geometry(grid).edge_nodes.shape[0], dtype=np.int32)
    table = grid.faces
    if table is None or table.family.size == 0:
        return bits
    _checked(table.names)
    row_bits = np.int32(1) << table.family.astype(np.int32)
    np.bitwise_or.at(bits, face_row_edges(grid), row_bits)
    return bits


def cf_flag_meanings(names: tuple[str, ...]) -> str:
    """The CF `flag_meanings` string of family names.

    CF allows letters, digits and `_.+@-` in a meaning, any other character becomes `_`.

    Parameters
    ----------
    names : tuple[str, ...]
        Family names. From `mesh.layout.cell_family_names` or `mesh.layout.edge_family_names`.

    Returns
    -------
    str
        Meanings separated by spaces.

    Raises
    ------
    MeshError
        When two names become equal once made CF-safe.
    """
    meanings = tuple(_NOT_CF_NAME.sub("_", name) for name in names)
    if len(set(meanings)) != len(meanings):
        raise MeshError(f"family names collide once made CF-safe: {list(names)}, rename one")
    return " ".join(meanings)


# %% the arrays of the mesh group
def ugrid(grid: Grid, *, crs_variable: bool = False) -> dict[str, np.ndarray]:
    """The arrays of the `mesh/` group that the mesh alone gives, with the stored dtypes.

    `face_zone` is present only when the grid has zones. `crs_variable` adds the scalar
    `crs`.

    Parameters
    ----------
    grid : Grid
        Mesh of the run. From `Prepared.model`.
    crs_variable : bool, optional
        Whether to add the scalar `crs` variable.

    Returns
    -------
    dict[str, np.ndarray]
        Arrays by name.

    Raises
    ------
    MeshError
        When the node or cell count does not fit int32.
    """
    geo = geometry(grid)
    xy = np.asarray(grid.vertices, dtype=np.float64)
    if grid.n_cells >= np.iinfo(np.int32).max or xy.shape[0] >= np.iinfo(np.int32).max:
        raise MeshError(f"the mesh ({xy.shape[0]} nodes) does not fit int32 connectivity")
    out = {
        "vertices": np.column_stack([xy[:, :2], np.zeros(xy.shape[0])]),
        "node_x": np.ascontiguousarray(xy[:, 0]),
        "node_y": np.ascontiguousarray(xy[:, 1]),
        "face_node_connectivity": np.asarray(grid.cells, dtype=np.int32),
        "face_x": np.ascontiguousarray(grid.centres[:, 0], dtype=np.float64),
        "face_y": np.ascontiguousarray(grid.centres[:, 1], dtype=np.float64),
        "face_family": _cell_family_bits(grid),
    }
    if grid.cell_zone is not None:
        out["face_zone"] = np.asarray(grid.cell_zone, dtype=np.int32)
    out["edge_node_connectivity"] = geo.edge_nodes.astype(np.int32)
    out["edge_face_connectivity"] = geo.edge_cells.astype(np.int32)
    out["edge_family"] = _edge_family_bits(grid)
    out["topology"] = np.zeros((), dtype=np.int32)
    if crs_variable:
        out["crs"] = np.zeros((), dtype=np.int32)
    return out


def ugrid_attrs(grid: Grid, *, crs_variable: bool = False) -> dict[str, dict[str, object]]:
    """Give the attributes of each array of `ugrid`.

    The attributes of the group sit under `mesh` and hold what the grid knows (`engine`, `crs`,
    `engine_seed`, `structured_shape`, sizes).

    Parameters
    ----------
    grid : Grid
        Mesh of the run. From `Prepared.model`.
    crs_variable : bool, optional
        Whether the arrays point to a `crs` variable. Set in `pipeline.fields._write_mesh`.

    Returns
    -------
    dict[str, dict[str, object]]
        Attributes by array name.
    """
    geo = geometry(grid)
    cell_names, edge_names = cell_family_names(grid), edge_family_names(grid)
    group: dict[str, object] = {"engine": grid.engine}
    if grid.crs is not None:
        group["crs"] = grid.crs
    if grid.seed is not None:
        group["engine_seed"] = int(grid.seed)
    group |= {"start_index": 0, "n_nodes": int(geo.n_nodes), "n_cells": grid.n_cells}
    if grid.shape is not None:
        group["structured_shape"] = [int(v) for v in grid.shape]
    attrs: dict[str, dict[str, object]] = {
        "mesh": group,
        "vertices": {
            "long_name": "Mesh node coordinates (x, y, z)",
            "units": "m",
            "cf_role": "mesh_node_coordinates",
        },
        "face_node_connectivity": {
            "cf_role": "face_node_connectivity",
            "long_name": "Mapping from every face to its corner nodes",
            "start_index": 0,
            "_FillValue": -1,
        },
        "face_family": _family_attrs(cell_names, "Line families each cell belongs to"),
        "edge_node_connectivity": {
            "cf_role": "edge_node_connectivity",
            "long_name": "Mapping from every edge to its two end nodes",
            "start_index": 0,
            "_FillValue": -1,
        },
        "edge_face_connectivity": {
            "cf_role": "edge_face_connectivity",
            "long_name": "Mapping from every edge to the cells on its two sides, -1 at the boundary",
            "start_index": 0,
            "_FillValue": -1,
        },
        "edge_family": _family_attrs(edge_names, "Face families each mesh edge lies on"),
        "topology": {
            "cf_role": "mesh_topology",
            "long_name": "UGRID 2D topology of the simulation mesh",
            "topology_dimension": 2,
            "node_coordinates": "node_x node_y",
            "face_node_connectivity": "face_node_connectivity",
            "face_coordinates": "face_x face_y",
            "edge_node_connectivity": "edge_node_connectivity",
            "edge_face_connectivity": "edge_face_connectivity",
            "face_dimension": "face",
            "edge_dimension": "edge",
        },
    }
    for axis in "xy":
        attrs[f"node_{axis}"] = {
            "standard_name": _AXIS_NAMES[axis],
            "long_name": f"{axis} coordinate of the mesh node",
            "units": "m",
        }
        attrs[f"face_{axis}"] = {
            "standard_name": _AXIS_NAMES[axis],
            "long_name": f"{axis} coordinate of the cell centre",
            "units": "m",
            "center_kind": grid.center_kind,
        }
    if grid.cell_zone is not None:
        attrs["face_zone"] = {
            "long_name": "Zone of each cell, an index into zone_names",
            "zone_names": list(grid.zone_names),
            "_FillValue": -1,
        }
    if crs_variable:
        for name in ("topology", "node_x", "node_y", "face_x", "face_y"):
            attrs[name]["grid_mapping"] = "crs"
    return attrs


def _family_attrs(names: tuple[str, ...], long_name: str) -> dict[str, object]:
    """Give the CF flag attributes of a family bit field.

    Parameters
    ----------
    names : tuple[str, ...]
        Family names in the order of the bits. From `mesh.layout.cell_family_names` or
        `mesh.layout.edge_family_names`.
    long_name : str
        Value of the `long_name` attribute.

    Returns
    -------
    dict[str, object]
        Attributes of the array.
    """
    return {
        "long_name": long_name,
        "flag_masks": [1 << k for k in range(len(names))],
        "flag_meanings": cf_flag_meanings(names),
        "family_names": list(names),
    }


# %% the family tables
def face_family_rows(grid: Grid):
    """Build the table `mesh_face_families`.

    It has one row per row of the face table, with its edge id and its zones as names.

    Parameters
    ----------
    grid : Grid
        Mesh of the run, from `Model.grid`.

    Returns
    -------
    pandas.DataFrame
        One row per face row.
    """
    import pandas as pd

    table = grid.faces
    n = 0 if table is None else table.family.size
    frame = {"face_row": np.arange(n, dtype=np.int32)}
    if n == 0:
        frame |= {"family": np.empty(0, dtype=object), "edge_id": np.empty(0, dtype=np.int32)}
        for name in ("node_a", "node_b", "cell_a", "cell_b"):
            frame[name] = np.empty(0, dtype=np.int32)
        frame |= {"zone_left": np.empty(0, dtype=object), "zone_right": np.empty(0, dtype=object)}
        return pd.DataFrame(frame)
    names = np.asarray(table.names, dtype=object)
    frame["family"] = names[table.family.astype(np.int64)]
    frame["edge_id"] = face_row_edges(grid).astype(np.int32)
    frame["node_a"] = table.node_a.astype(np.int32)
    frame["node_b"] = table.node_b.astype(np.int32)
    frame["cell_a"] = table.cell_a.astype(np.int32)
    frame["cell_b"] = table.cell_b.astype(np.int32)
    for name, index in (("zone_left", table.zone_left), ("zone_right", table.zone_right)):
        zones = np.asarray(grid.zone_names, dtype=object)
        column = np.full(n, None, dtype=object)
        known = index >= 0
        column[known] = zones[index[known]]
        frame[name] = column
    return pd.DataFrame(frame)


def cell_family_rows(grid: Grid):
    """Build the table `mesh_cell_families`.

    It has one row per cell of every chain. `position` counts from upstream and `offset_m` is NaN
    where the chain gives none.

    Parameters
    ----------
    grid : Grid
        Mesh of the run, from `Model.grid`.

    Returns
    -------
    pandas.DataFrame
        One row per chain cell.
    """
    import pandas as pd

    parts = [
        pd.DataFrame(
            {
                "family": np.full(c.cells.size, c.family, dtype=object),
                "chain_id": np.full(c.cells.size, c.chain_id, dtype=np.int32),
                "position": np.arange(c.cells.size, dtype=np.int32),
                "cell_id": c.cells.astype(np.int32),
                "offset_m": (
                    np.full(c.cells.size, np.nan)
                    if c.offset_m is None
                    else np.asarray(c.offset_m, dtype=np.float64)
                ),
            }
        )
        for c in grid.chains
    ]
    if not parts:
        return pd.DataFrame(
            {
                "family": np.empty(0, dtype=object),
                "chain_id": np.empty(0, dtype=np.int32),
                "position": np.empty(0, dtype=np.int32),
                "cell_id": np.empty(0, dtype=np.int32),
                "offset_m": np.empty(0, dtype=np.float64),
            }
        )
    return pd.concat(parts, ignore_index=True)
