"""What a run stores of its mesh: the UGRID arrays of the `mesh/` group and two family tables.

`ugrid(grid)` gives the arrays the v2 writes from the mesh alone, with the v2 dtypes, and
`ugrid_attrs(grid)` their attributes. The line families are kept as two int32 bit fields,
one per cell and one per mesh edge. Bit k of a cell is set when the cell belongs to the
family k (`Grid.family`), bit k of an edge when the edge lies on a face row of family k.
The two family tables of the run come from `face_family_rows` and `cell_family_rows`.
Layers, vertical layout and descent arrays belong to the model, not to this file.
"""

from __future__ import annotations

import re

import numpy as np

from hydromodpy.errors import MeshError
from hydromodpy.grid import Grid, edge_ids, geometry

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
"""Dimension names of each array of `ugrid`, as the v2 writes them."""

_NOT_CF_NAME = re.compile(r"[^A-Za-z0-9_.+@-]")
_AXIS_NAMES = {"x": "projection_x_coordinate", "y": "projection_y_coordinate"}


def cell_family_names(grid: Grid) -> tuple[str, ...]:
    """Family names of the cell bit field: chain families first, then face families.

    A name met twice owns one bit.
    """
    names = {c.family: None for c in grid.chains}
    if grid.faces is not None:
        names.update(dict.fromkeys(grid.faces.names))
    return _checked(tuple(names))


def edge_family_names(grid: Grid) -> tuple[str, ...]:
    """Family names of the edge bit field: the names of the face table."""
    return () if grid.faces is None else _checked(grid.faces.names)


def _checked(names: tuple[str, ...]) -> tuple[str, ...]:
    if len(names) > MAX_FAMILIES:
        raise MeshError(
            f"a mesh holds at most {MAX_FAMILIES} families in a bit field, got {len(names)}: "
            f"{list(names)}, merge some of them"
        )
    return names


def cell_family_bits(grid: Grid) -> np.ndarray:
    """The int32 family bit field of every cell."""
    bits = np.zeros(grid.n_cells, dtype=np.int32)
    for k, name in enumerate(cell_family_names(grid)):
        bits[grid.family(name)] |= np.int32(1 << k)
    return bits


def face_row_edges(grid: Grid) -> np.ndarray:
    """For every row of the face table, the rank of its mesh edge (index in `edge_nodes`)."""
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


def edge_family_bits(grid: Grid) -> np.ndarray:
    """The int32 family bit field of every mesh edge."""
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
    """
    meanings = tuple(_NOT_CF_NAME.sub("_", name) for name in names)
    if len(set(meanings)) != len(meanings):
        raise MeshError(f"family names collide once made CF-safe: {list(names)}, rename one")
    return " ".join(meanings)


def ugrid(grid: Grid, *, crs_variable: bool = False) -> dict[str, np.ndarray]:
    """The arrays of the `mesh/` group that the mesh alone gives, with the v2 dtypes.

    `vertices` is (n, 3) with z = 0, `face_node_connectivity` int32 padded with -1, the
    edge tables hold int32 and the two family fields are bit fields. `face_zone` is present
    only when the grid has zones. `crs_variable` adds the scalar `crs` the v2 copies from the
    root of the store when the run has a CRS.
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
        "face_family": cell_family_bits(grid),
    }
    if grid.cell_zone is not None:
        out["face_zone"] = np.asarray(grid.cell_zone, dtype=np.int32)
    out["edge_node_connectivity"] = geo.edge_nodes.astype(np.int32)
    out["edge_face_connectivity"] = geo.edge_cells.astype(np.int32)
    out["edge_family"] = edge_family_bits(grid)
    out["topology"] = np.zeros((), dtype=np.int32)
    if crs_variable:
        out["crs"] = np.zeros((), dtype=np.int32)
    return out


def ugrid_attrs(grid: Grid, *, crs_variable: bool = False) -> dict[str, dict[str, object]]:
    """The attributes of each array of `ugrid`, and under `mesh` those of the group.

    The group attributes hold what the grid knows (`engine`, `crs`, `engine_seed`,
    `structured_shape`, sizes). The step that wrote the grid adds `engine_version`, the
    request hash, the quality report and the library versions.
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
    return {
        "long_name": long_name,
        "flag_masks": [1 << k for k in range(len(names))],
        "flag_meanings": cf_flag_meanings(names),
        "family_names": list(names),
    }


def face_family_rows(grid: Grid):
    """Table `mesh_face_families` (without `sim_id`): one row per row of the face table.

    Columns `face_row`, `edge_id`, `node_a`, `node_b`, `cell_a`, `cell_b` int32, `family`
    str, `zone_left` and `zone_right` str or None, as the v2 stores them.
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
    for name in ("node_a", "node_b", "cell_a", "cell_b"):
        frame[name] = getattr(table, name).astype(np.int32)
    for name in ("zone_left", "zone_right"):
        index = getattr(table, name)
        zones = np.asarray(grid.zone_names, dtype=object)
        column = np.full(n, None, dtype=object)
        known = index >= 0
        column[known] = zones[index[known]]
        frame[name] = column
    return pd.DataFrame(frame)


def cell_family_rows(grid: Grid):
    """Table `mesh_cell_families` (without `sim_id`): one row per cell of every chain.

    Columns `family` str, `chain_id`, `position`, `cell_id` int32, `offset_m` float64 with
    NaN where the chain gives no offset. `position` counts from upstream.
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
