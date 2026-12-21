"""The descent D and the routing on its graph, against values of the v2 and the oracle.

`EXPECTED` holds the arrays the v2 returned on the small meshes built below, computed once
with the v2 `build_descent` and its distance and routing functions.
"""

from __future__ import annotations

import json
import warnings
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from hydromodpy.errors import TerrainError
from hydromodpy.terrain.dem import Raster
from hydromodpy.terrain.descent import (
    Descent,
    build_descent,
    channel_exits,
    dam_foot_cells,
    descent_basin,
    descent_from_stored_mesh,
    descent_graph,
    drains_to,
    fill_depressions_on_graph,
    pin_channel,
    priority_flood,
    read_channel_tree,
    stopping_receiver,
    without_adjacency,
)
from hydromodpy.terrain.routing import (
    accumulate_on_downhill_graph,
    build_downhill_graph,
    cell_adjacency_from_face_connectivity,
    cell_centroids_from_mesh,
    domain_edge_cells,
    downslope_distance_to_mask,
    largest_drainable_share,
    longest_descent_length,
    mean_downslope_distance,
    resolve_diagonal_neighbors,
    resolve_outlet,
    route_release_to_discharge,
    shared_node_adjacency,
    upstream_area,
)

NOTES = Path("/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21")
ORACLE = NOTES / "oracle/cases/projects"

EXPECTED = json.loads(
    """
{
"pit_plane": {"receiver": [-1, 0, 1, 2, 3, 4, 0, 0, 1, 2, 3, 4, 6, 6, 7, 8, 15, 10, 12, 12, 13, 15, 15, 16, 18, 18, 19, 20, 21, 22, 24, 24, 25, 26, 27, 28], "surface": [10.0, 11.0, 12.0, 13.0, 14.0, 15.0, 11.0, 12.0, 13.0, 14.0, 15.0, 16.0, 12.0, 13.0, 14.0, 13.001, 16.0, 17.0, 13.0, 14.0, 15.0, 16.0, 17.0, 18.0, 14.0, 15.0, 16.0, 17.0, 18.0, 19.0, 15.0, 16.0, 17.0, 18.0, 19.0, 20.0], "raised": [15], "seeds": [0, 1, 2, 3, 4, 5, 6, 11, 12, 17, 18, 23, 24, 29, 30, 31, 32, 33, 34, 35], "pinned": [], "report": [1, 8.001, 0, 0.0, 0, 0.0], "diag": true, "acc": [36.0, 18.0, 8.0, 6.0, 3.0, 1.0, 15.0, 2.0, 9.0, 1.0, 2.0, 1.0, 10.0, 4.0, 1.0, 8.0, 2.0, 1.0, 6.0, 3.0, 3.0, 3.0, 2.0, 1.0, 3.0, 2.0, 2.0, 2.0, 2.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0], "dist": [0.0, 1.0, 2.0, 3.0, 4.0, 5.0, 1.0, 1.4142135623730951, 2.414213562373095, 3.414213562373095, 4.414213562373095, 5.414213562373095, 2.0, 2.414213562373095, 2.8284271247461903, 3.82842712474619, 4.82842712474619, 5.82842712474619, 3.0, 3.414213562373095, 3.82842712474619, 4.82842712474619, 5.242640687119285, 6.242640687119285, 4.0, 4.414213562373095, 4.82842712474619, 5.242640687119285, 6.242640687119285, 6.65685424949238, 5.0, 5.414213562373095, 5.82842712474619, 6.242640687119285, 6.65685424949238, 7.65685424949238], "summary": [4.9619357416820975, 7.65685424949238, 36, 36, 0, 0], "longest": 7.65685424949238, "outlet": 0, "outlet_within": 0, "routed": [629.0, 258.0, 61.0, 50.0, 20.0, 5.0, 350.0, 21.0, 197.0, 9.0, 27.0, 11.0, 250.0, 94.0, 14.0, 189.0, 39.0, 17.0, 160.0, 78.0, 81.0, 84.0, 51.0, 23.0, 85.0, 57.0, 59.0, 61.0, 63.0, 29.0, 30.0, 31.0, 32.0, 33.0, 34.0, 35.0], "upstream": [144.0, 72.0, 32.0, 24.0, 12.0, 4.0, 60.0, 8.0, 36.0, 4.0, 8.0, 4.0, 40.0, 16.0, 4.0, 32.0, 8.0, 4.0, 24.0, 12.0, 12.0, 12.0, 8.0, 4.0, 12.0, 8.0, 8.0, 8.0, 8.0, 4.0, 4.0, 4.0, 4.0, 4.0, 4.0, 4.0], "share": 1.0, "target": 0},
"bowl_chd": {"receiver": [8, 9, 9, 10, 11, 11, 12, 15, 16, 16, 17, 18, 18, 19, 15, 16, 24, 24, 24, 18, 19, 22, 23, 24, -1, 24, 25, 26, 29, 30, 24, 24, 24, 32, 33, 29, 30, 30, 31, 32, 32, 33, 36, 37, 37, 38, 39, 39, 40], "surface": [23.0, 18.0, 15.0, 14.0, 15.0, 18.0, 23.0, 18.0, 13.0, 10.0, 9.0, 10.0, 13.0, 18.0, 15.0, 10.0, 7.0, 6.0, 7.0, 10.0, 15.0, 14.0, 9.0, 6.0, 5.0, 6.0, 9.0, 14.0, 15.0, 10.0, 7.0, 6.0, 7.0, 10.0, 15.0, 18.0, 13.0, 10.0, 9.0, 10.0, 13.0, 18.0, 23.0, 18.0, 15.0, 14.0, 15.0, 18.0, 23.0], "raised": [], "seeds": [0, 1, 2, 3, 4, 5, 6, 7, 13, 14, 20, 21, 24, 27, 28, 34, 35, 41, 42, 43, 44, 45, 46, 47, 48], "pinned": [], "report": [0, 0.0, 0, 0.0, 0, 0.0], "diag": true},
"lake_valley": {"receiver": [14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 26, 27, 28, 29, 30, 31, 32, 33, 34, 35, 36, 37, 38, 39, 40, 41, 42, 43, 44, 44, 46, 47, 48, 49, 50, 51, 52, 53, 54, 54, -1, 42, 43, 44, 45, 46, 47, 48, 49, 50, 51, 52, 53, 54, 42, 43, 44, 44, 46, 47, 48, 49, 50, 51, 52, 53, 54, 54, 56, 57, 58, 59, 60, 61, 62, 63, 64, 65, 66, 67, 68, 69, 70, 71, 72, 73, 74, 75, 76, 77, 78, 79, 80, 81, 82, 83], "surface": [19.0, 19.0, 19.0, 19.0, 19.0, 19.0, 19.0, 19.0, 19.0, 19.0, 19.0, 19.0, 19.0, 19.0, 16.0, 16.0, 16.0, 16.0, 16.0, 16.0, 16.0, 16.0, 16.0, 16.0, 16.0, 16.0, 16.0, 16.0, 13.0, 13.0, 13.0, 13.0, 13.0, 13.0, 13.0, 13.0, 13.0, 13.0, 13.0, 13.0, 13.0, 13.0, 0.0, 1.0, 2.0, 6.0, 6.001, 6.002000000000001, 6.003000000000001, 6.004000000000001, 6.005000000000002, 6.006000000000002, 8.0, 9.0, 10.0, 11.0, 13.0, 13.0, 13.0, 13.0, 13.0, 13.0, 13.0, 13.0, 13.0, 13.0, 13.0, 13.0, 13.0, 13.0, 16.0, 16.0, 16.0, 16.0, 16.0, 16.0, 16.0, 16.0, 16.0, 16.0, 16.0, 16.0, 16.0, 16.0, 19.0, 19.0, 19.0, 19.0, 19.0, 19.0, 19.0, 19.0, 19.0, 19.0, 19.0, 19.0, 19.0, 19.0], "raised": [46, 47, 48, 49, 50, 51], "seeds": [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 27, 28, 41, 42, 55, 56, 69, 70, 83, 84, 85, 86, 87, 88, 89, 90, 91, 92, 93, 94, 95, 96, 97], "pinned": [], "report": [2, 3.0010000000000003, 4, 3.0040000000000013, 0, 0.0], "diag": true},
"channel_sill": {"receiver": [1, 2, 3, -1, 3, 4, 5, 1, 2, 3, 3, 3, 4, 5, 8, 9, 10, 10, 10, 11, 12, 15, 30, 17, 17, 17, 18, 19, 22, 30, 24, 24, 24, 25, 26, 29, 30, 30, 31, 32, 32, 33, 36, 37, 37, 38, 39, 39, 40, 43, 44, 52, 45, 52, 46, 47, 50, 51, 52, 52, 52, 53, 54, 57, 58, 59, 59, 59, 60, 61, 64, 65, 66, 66, 66, 67, 68, 71, 72, 73, 73, 73, 74, 75], "surface": [8.0, 6.0, 4.0, 2.0, 4.0, 6.0, 8.0, 9.0, 7.0, 5.0, 3.0, 5.0, 7.0, 9.0, 10.0, 8.0, 6.0, 4.0, 6.0, 8.0, 10.0, 11.0, 9.0, 7.0, 5.0, 7.0, 9.0, 11.0, 12.0, 10.0, 5.002, 9.0, 8.0, 10.0, 12.0, 13.0, 11.0, 9.0, 9.001, 9.0, 11.0, 13.0, 14.0, 12.0, 10.0, 9.001999999999999, 10.0, 12.0, 14.0, 15.0, 13.0, 11.0, 9.002999999999998, 11.0, 13.0, 15.0, 16.0, 14.0, 12.0, 10.0, 12.0, 14.0, 16.0, 17.0, 15.0, 13.0, 11.0, 13.0, 15.0, 17.0, 18.0, 16.0, 14.0, 12.0, 14.0, 16.0, 18.0, 19.0, 17.0, 15.0, 13.0, 15.0, 17.0, 19.0], "raised": [30, 38, 45, 52], "seeds": [0, 1, 2, 3, 4, 5, 6, 7, 13, 14, 20, 21, 27, 28, 34, 35, 41, 42, 48, 49, 55, 56, 62, 63, 69, 70, 76, 77, 78, 79, 80, 81, 82, 83], "pinned": [10, 17, 24, 31, 38, 45, 52, 59, 66, 73], "report": [4, 2.502, 0, 0.0, 3, 2.0009999999999994], "diag": true},
"tri_rough": {"receiver": [-1, 0, 5, 0, -1, 4, 7, 4, 9, -1, 3, 10, 5, 20, 7, 22, 9, 16, 19, 16, 23, 20, -1, 22, 25, -1, 19, 26, 31, 28, 31, -1], "surface": [10.257, 10.71, 12.404, 11.746, 10.282, 11.299, 11.437, 10.479, 12.204, 10.341, 11.747, 11.748, 11.299999999999999, 11.76, 12.214, 12.869, 10.853, 11.946, 12.089, 10.878, 10.943, 12.92, 10.895, 10.942, 12.675, 11.754999999999999, 11.414, 12.32, 10.274, 12.121, 11.123, 10.273], "raised": [10, 11, 12, 20, 28], "seeds": [0, 1, 2, 4, 6, 9, 14, 17, 22, 25, 27, 29, 30, 31], "pinned": [], "report": [5, 0.9390000000000001, 0, 0.0, 0, 0.0], "diag": false, "acc": [5.0, 1.0, 1.0, 3.0, 7.0, 3.0, 1.0, 3.0, 1.0, 8.0, 2.0, 1.0, 1.0, 1.0, 1.0, 1.0, 6.0, 1.0, 1.0, 4.0, 3.0, 1.0, 6.0, 4.0, 1.0, 2.0, 2.0, 1.0, 2.0, 1.0, 1.0, 4.0], "dist": [0.0, 0.4714045207910317, Infinity, 0.7453559924999299, Infinity, Infinity, Infinity, Infinity, Infinity, Infinity, 1.4907119849998598, 1.9621165057908918, Infinity, Infinity, Infinity, Infinity, Infinity, Infinity, Infinity, Infinity, Infinity, Infinity, Infinity, Infinity, Infinity, Infinity, Infinity, Infinity, Infinity, Infinity, Infinity, Infinity], "summary": [Infinity, Infinity, 32, 5, 27, 0], "longest": 1.9621165057908918, "outlet": 9, "outlet_within": 9, "routed": [24.0, 0.0, 2.0, 24.0, 50.0, 19.0, 6.0, 27.0, 8.0, 140.0, 21.0, 11.0, 12.0, 13.0, 14.0, 15.0, 123.0, 17.0, 18.0, 90.0, 54.0, 21.0, 114.0, 77.0, 24.0, 49.0, 53.0, 27.0, 57.0, 29.0, 30.0, 118.0], "upstream": [20.0, 4.0, 4.0, 12.0, 28.0, 12.0, 4.0, 12.0, 4.0, 32.0, 8.0, 4.0, 4.0, 4.0, 4.0, 4.0, 24.0, 4.0, 4.0, 16.0, 12.0, 4.0, 24.0, 16.0, 4.0, 8.0, 8.0, 4.0, 8.0, 4.0, 4.0, 16.0], "share": 0.25, "target": 0},
"outlet_seed": {"receiver": [7, 7, 8, 8, 3, 4, 7, -1, 7, 8, 4, 4, 7, 7, 8, 8, 11, 11, 12, 12, 19, 26, 21, 16, 19, 19, 19, 26, 29, 23, 31, 26, 26, 26, 29, 29], "surface": [12.415, 12.724, 12.145999999999999, 11.757, 11.758, 12.65, 11.725, 10.936, 11.246, 14.398, 13.657, 12.704, 12.305, 14.223, 14.293, 14.433, 13.376999999999999, 13.979, 13.53, 12.306, 13.767, 13.283, 15.338999999999999, 13.377999999999998, 14.038, 14.91, 13.282, 15.586, 15.817, 13.556, 14.622, 13.283, 14.61, 14.71, 14.309999999999999, 14.975], "raised": [4, 19, 21, 23, 31], "seeds": [7], "pinned": [], "report": [5, 0.4789999999999992, 0, 0.0, 0, 0.0], "diag": true}
}
"""
)


# Small meshes. Cell (row, col) is numbered row * ncol + col.


def quad_mesh(nrow: int, ncol: int) -> tuple[np.ndarray, np.ndarray]:
    per_row = ncol + 1
    corner = (np.arange(nrow)[:, None] * per_row + np.arange(ncol)[None, :]).reshape(-1)
    connectivity = np.column_stack([corner, corner + 1, corner + per_row + 1, corner + per_row])
    xx, yy = np.meshgrid(np.arange(ncol + 1.0), np.arange(nrow + 1.0))
    return np.column_stack([xx.ravel(), yy.ravel()]), connectivity


def centres(nrow: int, ncol: int) -> np.ndarray:
    rows, cols = np.divmod(np.arange(nrow * ncol), ncol)
    return np.column_stack([cols + 0.5, rows + 0.5])


def triangles(nrow: int, ncol: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    vertices, quads = quad_mesh(nrow, ncol)
    rows = []
    for a, b, c, d in quads.tolist():
        rows += [[a, b, c, -1], [a, c, d, -1]]
    connectivity = np.asarray(rows)
    return vertices, connectivity, cell_centroids_from_mesh(vertices, connectivity)


def pit_plane() -> dict:
    n = 6
    rows, cols = np.meshgrid(np.arange(n), np.arange(n), indexing="ij")
    top = 10.0 + rows + cols
    top[2, 3] = 5.0
    return {"top": top.reshape(-1), "mesh": quad_mesh(n, n), "centres": centres(n, n), "kw": {}}


def bowl_constant_head() -> dict:
    n = 7
    rows, cols = np.meshgrid(np.arange(n), np.arange(n), indexing="ij")
    head = np.zeros(n * n, dtype=bool)
    head[3 * n + 3] = True
    return {
        "top": (5.0 + (rows - 3) ** 2 + (cols - 3) ** 2).reshape(-1),
        "mesh": quad_mesh(n, n),
        "centres": centres(n, n),
        "kw": {"base_level": head},
    }


def lake_valley() -> dict:
    nrow, ncol, axis = 7, 14, 3
    rows, _ = np.meshgrid(np.arange(nrow), np.arange(ncol), indexing="ij")
    top = 10.0 + 3.0 * np.abs(rows - axis)
    profile = [0.0, 1.0, 2.0, 6.0, 3.0, 5.0, 4.0, 3.0, 3.5, 4.5, 8.0, 9.0, 10.0, 11.0]
    top[axis, :] = profile
    lake = np.full(nrow * ncol, -1)
    lake[[axis * ncol + col for col in (6, 7, 8, 9)]] = 0
    return {
        "top": top.reshape(-1),
        "mesh": quad_mesh(nrow, ncol),
        "centres": centres(nrow, ncol),
        "kw": {"lake_of": lake},
    }


def channel_sill() -> dict:
    nrow, ncol, axis = 12, 7, 3
    rows, cols = np.meshgrid(np.arange(nrow), np.arange(ncol), indexing="ij")
    top = 2.0 + rows + 2.0 * np.abs(cols - axis)
    top[4, 3] = 9.0
    top[4, 2] = 2.5
    channel = np.zeros(nrow * ncol, dtype=bool)
    pin = np.full(nrow * ncol, -1)
    for row in range(nrow):
        channel[row * ncol + axis] = True
        if row > 0:
            pin[row * ncol + axis] = (row - 1) * ncol + axis
    return {
        "top": top.reshape(-1),
        "mesh": quad_mesh(nrow, ncol),
        "centres": centres(nrow, ncol),
        "kw": {"channel": channel, "pinned_receiver": pin},
    }


def rough_triangles() -> dict:
    vertices, connectivity, centroids = triangles(4, 4)
    top = 10.0 + np.round(np.random.default_rng(3).uniform(0, 3, connectivity.shape[0]), 3)
    return {"top": top, "mesh": (vertices, connectivity), "centres": centroids, "kw": {}}


def seeded_at_outlet() -> dict:
    n = 6
    rows, cols = np.meshgrid(np.arange(n), np.arange(n), indexing="ij")
    noise = np.round(np.random.default_rng(5).uniform(0, 3, (n, n)), 3)
    top = (10.0 + 0.5 * rows + 0.3 * cols + noise).reshape(-1)
    return {
        "top": top,
        "mesh": quad_mesh(n, n),
        "centres": centres(n, n),
        "kw": {"outlet": int(np.argmin(top))},
    }


CASES = {
    "pit_plane": pit_plane,
    "bowl_chd": bowl_constant_head,
    "lake_valley": lake_valley,
    "channel_sill": channel_sill,
    "tri_rough": rough_triangles,
    "outlet_seed": seeded_at_outlet,
}


def descend(name: str) -> Descent:
    case = CASES[name]()
    options = dict(case["kw"])
    options.setdefault("routable", np.ones(case["top"].size, dtype=bool))
    return build_descent(case["top"], case["mesh"][1], centroids=case["centres"], **options)


@pytest.mark.parametrize("name", list(CASES))
def test_descent_equals_the_v2(name: str) -> None:
    expected = EXPECTED[name]
    descent = descend(name)

    assert descent.receiver.dtype == np.int64
    assert descent.receiver.tolist() == expected["receiver"]
    assert descent.surface.tolist() == expected["surface"]
    assert np.flatnonzero(descent.raised).tolist() == expected["raised"]
    assert np.flatnonzero(descent.base_level).tolist() == expected["seeds"]
    assert np.flatnonzero(descent.pinned).tolist() == expected["pinned"]
    assert descent.diagonal_neighbors is expected["diag"]
    report = [
        descent.n_raised,
        descent.max_raise_m,
        descent.n_lake_flooded,
        descent.max_lake_flood_m,
        descent.n_pinned_raised,
        descent.max_pinned_raise_m,
    ]
    assert report == pytest.approx(expected["report"], abs=1e-12)


@pytest.mark.parametrize("name", ["pit_plane", "tri_rough"])
def test_routing_equals_the_v2(name: str) -> None:
    expected = EXPECTED[name]
    descent = descend(name)
    graph = descent.metric.graph
    n_cells = graph.active.size
    target = np.zeros(n_cells, dtype=bool)
    target[expected["target"]] = True

    assert accumulate_on_downhill_graph(graph, np.ones(n_cells)).tolist() == expected["acc"]
    distance = downslope_distance_to_mask(descent.metric, target)
    assert distance.tolist() == pytest.approx(expected["dist"], rel=1e-14)
    summary = mean_downslope_distance(
        distance, np.ones(n_cells, dtype=bool), weights=np.arange(1.0, n_cells + 1)
    )
    got = [summary.mean_m, summary.max_m, summary.n_support, summary.n_reached]
    assert got + [summary.n_unreachable, summary.n_undefined] == pytest.approx(expected["summary"])
    assert longest_descent_length(descent.metric, target) == pytest.approx(expected["longest"])
    assert resolve_outlet(descent.metric) == expected["outlet"]
    half = np.arange(n_cells) < n_cells // 2
    assert resolve_outlet(descent.metric, within=half) == expected["outlet_within"]

    release = np.arange(n_cells, dtype=float)
    routed = route_release_to_discharge(release, graph, catchment_mask=np.arange(n_cells) >= 2)
    assert routed.tolist() == expected["routed"]
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        area = upstream_area(
            np.full(n_cells, 4.0), graph, catchment_mask=np.ones(n_cells, dtype=bool)
        )
    assert area.m2.tolist() == expected["upstream"]
    assert area.largest_drainable_share == pytest.approx(expected["share"])


def test_the_top_is_left_as_it_was() -> None:
    case = pit_plane()
    before = case["top"].copy()
    descend("pit_plane")

    assert np.array_equal(case["top"], before)
    assert not descend("pit_plane").surface[2 * 6 + 3] == before[2 * 6 + 3]


# Properties the consumers rely on.


def test_a_cell_a_hair_above_the_flood_level_is_raised_and_drains() -> None:
    hair = 0.0 + 1.0e-3 + 2.0e-10
    top = np.full((3, 5), 10.0)
    top[1, :] = [0.0, 0.0, hair, 5.0, 10.0]
    vertices, connectivity = quad_mesh(3, 5)

    descent = build_descent(
        top.reshape(-1),
        connectivity,
        centroids=centres(3, 5),
        routable=np.ones(15, dtype=bool),
    )

    assert descent.raised[7]
    assert np.all(descent.receiver[~descent.base_level] >= 0)


def test_a_constant_head_cell_keeps_its_descent_and_stops_the_walks() -> None:
    n = 7
    rows, cols = np.meshgrid(np.arange(n), np.arange(n), indexing="ij")
    head_cell = 3 * n + 3
    head = np.zeros(n * n, dtype=bool)
    head[head_cell] = True
    vertices, connectivity = quad_mesh(n, n)

    descent = build_descent(
        (10.0 + rows + 0.1 * cols).reshape(-1),
        connectivity,
        centroids=centres(n, n),
        routable=np.ones(n * n, dtype=bool),
        base_level=head,
    )
    accumulated = accumulate_on_downhill_graph(descent.metric.graph, np.ones(n * n))

    outlets = descent.routable & (descent.receiver < 0)
    assert np.isclose(accumulated[outlets].sum(), n * n)
    assert descent.receiver[head_cell] >= 0
    assert stopping_receiver(descent)[head_cell] == -1
    assert accumulated[descent.receiver[head_cell]] > accumulated[head_cell]


def test_the_stored_arrays_give_the_graph_back() -> None:
    descent = descend("pit_plane")

    graph = descent_graph(descent.receiver, descent.surface)

    assert np.array_equal(graph.downstream, descent.receiver)
    assert np.array_equal(graph.active, descent.routable)
    ones = np.ones(graph.active.size)
    assert np.array_equal(
        accumulate_on_downhill_graph(graph, ones),
        accumulate_on_downhill_graph(descent.metric.graph, ones),
    )


def test_a_stored_mesh_rebuilds_the_plain_flood() -> None:
    case = pit_plane()
    vertices, connectivity = case["mesh"]

    rebuilt = descent_from_stored_mesh(case["top"], connectivity, vertices)

    assert rebuilt.receiver.tolist() == EXPECTED["pit_plane"]["receiver"]
    assert not rebuilt.constant_head.any() and not rebuilt.channel.any()


def test_the_pins_hold_the_channel_where_the_top_climbs() -> None:
    descent = descend("channel_sill")

    walk = [4 * 7 + 3]
    while descent.receiver[walk[-1]] >= 0:
        walk.append(int(descent.receiver[walk[-1]]))

    assert walk == [31, 24, 17, 10, 3]
    assert descent.n_pinned == 10
    assert descent.raised[[38, 45, 52]].all() and not descent.raised[31]
    assert np.all(np.diff(descent.surface[walk]) < 0)


def test_the_dam_foot_drops_a_lake_cell() -> None:
    descent = descend("lake_valley")

    feet = dam_foot_cells(descent, {"a": 3 * 14 + 4, "b": 3 * 14 + 7, "c": 3 * 14 + 4})

    assert feet.dtype == np.int64
    assert feet.tolist() == [3 * 14 + 4]


# The basin.


def test_seeded_at_the_outlet_the_basin_is_the_whole_part() -> None:
    case = seeded_at_outlet()
    outlet = case["kw"]["outlet"]
    descent = descend("outlet_seed")
    areas = np.full(36, 2.0)

    basin = descent_basin(descent, cell_area_m2=areas, near=tuple(case["centres"][outlet]))

    assert basin.outlet == outlet and basin.rule == "near_point" and basin.is_catchment
    assert basin.mask.all() and basin.mask.dtype == bool
    assert basin.area_m2 == 72.0
    assert descent.base_level[outlet]


def test_the_rule_says_how_the_outlet_was_found() -> None:
    descent = descend("pit_plane")
    areas = np.ones(36)
    west = (np.arange(36) % 6) < 3

    near = descent_basin(descent, cell_area_m2=areas, near=(0.5, 0.5))
    within = descent_basin(descent, cell_area_m2=areas, within=west)
    largest = descent_basin(descent, cell_area_m2=areas)

    assert (near.rule, within.rule, largest.rule) == (
        "near_point",
        "within_polygon",
        "largest_basin",
    )
    assert near.is_catchment and within.is_catchment and not largest.is_catchment
    assert west[within.outlet]
    assert np.array_equal(largest.mask, drains_to(descent, largest.outlet))


def test_without_adjacency_keeps_the_rest() -> None:
    descent = descend("pit_plane")

    light = without_adjacency(descent)

    assert light.adjacency is None
    assert np.array_equal(light.receiver, descent.receiver)
    assert replace(light, basin=None).basin is None


# The kernels.


def test_the_shared_node_adjacency_is_the_d8_neighbourhood() -> None:
    _, connectivity = quad_mesh(3, 3)

    by_node = shared_node_adjacency(connectivity, n_cells=9)
    by_face = cell_adjacency_from_face_connectivity(connectivity, n_cells=9)

    assert [len(cells) for cells in by_node] == [3, 5, 3, 5, 8, 5, 3, 5, 3]
    assert [len(cells) for cells in by_face] == [2, 3, 2, 3, 4, 3, 2, 3, 2]
    assert by_node[0] == {1, 3, 4}


def test_the_rim_of_a_mesh_is_read_off_its_faces() -> None:
    _, quads = quad_mesh(4, 4)
    _, triangle_rows, _ = triangles(4, 4)

    assert domain_edge_cells(quads, np.ones(16, dtype=bool)).sum() == 12
    assert domain_edge_cells(triangle_rows, np.ones(32, dtype=bool)).sum() == 14
    hole = np.ones(16, dtype=bool)
    hole[5] = False
    assert domain_edge_cells(quads, hole).sum() == 14


def test_d8_falls_back_to_faces_off_a_quad_mesh() -> None:
    _, quads = quad_mesh(3, 3)
    _, triangle_rows, _ = triangles(3, 3)

    assert resolve_diagonal_neighbors(quads, n_cells=9, requested=True)
    assert not resolve_diagonal_neighbors(quads, n_cells=9, requested=False)
    assert not resolve_diagonal_neighbors(triangle_rows, n_cells=18, requested=True)


def test_the_centroid_is_the_mean_of_the_vertices() -> None:
    vertices, connectivity = quad_mesh(2, 3)

    assert np.array_equal(cell_centroids_from_mesh(vertices, connectivity), centres(2, 3))


def test_the_steepest_descent_takes_the_drop_per_metre_and_ties_to_the_lowest_id() -> None:
    top = np.array([5.0, 4.0, 4.0, 1.0])  # cell 0 sees cells 1 and 2 at the same drop
    adjacency = [{1, 2}, {0, 3}, {0, 3}, {1, 2}]
    centroids = np.array([[0.0, 0.0], [1.0, 0.0], [0.0, 1.0], [1.0, 1.0]])

    graph = build_downhill_graph(
        top, np.zeros((4, 4), dtype=int), centroids=centroids, adjacency=adjacency
    )

    assert graph.downstream.tolist() == [1, 3, 3, -1]
    assert graph.order.tolist()[0] == 0


def test_the_flood_raises_a_pit_by_one_step_per_cell() -> None:
    adjacency = [{1}, {0, 2}, {1, 3}, {2, 4}, {3}]

    surface, raised = priority_flood(
        np.array([0.0, 5.0, 1.0, 5.0, 2.0]),
        adjacency,
        np.array([1, 0, 0, 0, 0], dtype=bool),
        step=0.5,
    )

    assert surface.tolist() == [0.0, 5.0, 5.5, 6.0, 6.5]
    assert raised.tolist() == [False, False, True, False, True] or raised.tolist() == [
        False,
        False,
        True,
        True,
        True,
    ]


def test_filling_reports_what_it_raised() -> None:
    adjacency = [{1}, {0, 2}, {1}]

    report = fill_depressions_on_graph(
        np.array([0.0, 3.0, 1.0]), adjacency, np.array([True, False, False]), epsilon=0.25
    )

    assert report.surface.tolist() == [0.0, 3.0, 3.25]
    assert report.n_filled == 1 and report.max_fill == pytest.approx(2.25)
    assert report.filled_fraction == pytest.approx(1 / 3)


def test_the_distance_is_infinite_where_no_target_is_met_and_nan_off_the_graph() -> None:
    descent = descend("pit_plane")
    off = np.zeros(36, dtype=bool)

    empty = downslope_distance_to_mask(descent.metric, off)
    summary = mean_downslope_distance(empty, np.ones(36, dtype=bool))
    capped = mean_downslope_distance(empty, np.ones(36, dtype=bool), saturation_cap_m=10.0)

    assert np.isinf(empty).all()
    assert summary.n_unreachable == 36 and np.isinf(summary.mean_m)
    assert capped.mean_m == 10.0 and capped.max_m == 10.0


def test_the_drainable_share_warns_far_from_one() -> None:
    areas = np.ones(4)

    with pytest.warns(UserWarning, match="meaningless"):
        share = largest_drainable_share(
            areas, np.array([1.0, 1.0, 1.0, 1.0]), np.ones(4, dtype=bool)
        )
    assert share == 0.25
    assert largest_drainable_share(areas, areas, np.zeros(4, dtype=bool)) is None


# The channel tree on the cells.


def _stripe() -> tuple[Raster, Raster, Raster]:
    transform = (10.0, 0.0, 0.0, 0.0, -10.0, 30.0)
    link = np.zeros((3, 6))
    link[1, :] = 1.0
    pointer = np.zeros((3, 6), dtype=np.int16)
    pointer[1, :] = 2  # east
    accumulation = np.zeros((3, 6))
    accumulation[1, :] = np.arange(1.0, 7.0)
    return (
        Raster(link, transform, None, -1.0),
        Raster(pointer, transform, None, None),
        Raster(accumulation, transform, None, None),
    )


def _stripe_labels() -> np.ndarray:
    labels = np.full((3, 6), -1)
    labels[1, :] = [0, 0, 1, 1, 2, 2]
    return labels


def test_a_channel_runs_from_cell_to_cell_along_the_pointer() -> None:
    tree = read_channel_tree(*_stripe(), bounds=(0.0, 0.0, 60.0, 30.0))
    exits = channel_exits(tree, _stripe_labels(), n_cells=3)

    pinned, channel = pin_channel(exits, routable=np.ones(3, dtype=bool), lake_of=np.full(3, -1))
    pinned_lake, channel_lake = pin_channel(
        exits, routable=np.ones(3, dtype=bool), lake_of=np.array([-1, -1, 0])
    )

    assert exits.holds_a.tolist() == [True, True, True]
    assert exits.next_cell.tolist() == [1, 2, -1]
    assert exits.next_on_a.tolist() == [True, True, False]
    assert pinned.tolist() == [1, 2, -1] and channel.tolist() == [True, True, True]
    assert pinned_lake.tolist() == [1, -1, -1] and channel_lake.tolist() == [True, True, False]


def test_the_window_around_the_mesh_keeps_one_pixel_of_margin() -> None:
    link, pointer, accumulation = _stripe()

    tree = read_channel_tree(link, pointer, accumulation, bounds=(20.0, 10.0, 40.0, 20.0))

    assert tree.link.shape == (3, 4)
    assert tree.transform == (10.0, 0.0, 10.0, 0.0, -10.0, 30.0)
    assert tree.pointer.dtype == np.int64


# Refusals: the category, the code and the sentence.


def _plane3() -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    vertices, connectivity = quad_mesh(3, 3)
    return np.add.outer(np.arange(3.0), np.arange(3.0)).reshape(-1), connectivity, centres(3, 3)


def _mask6(*cells: int) -> np.ndarray:
    mask = np.zeros(36, dtype=bool)
    mask[list(cells)] = True
    return mask


def _pins6(**links: int) -> np.ndarray:
    pins = np.full(36, -1, dtype=int)
    for donor, target in links.items():
        pins[int(donor.removeprefix("c"))] = target
    return pins


A, B, C = 14, 15, 21
LAKE6 = np.where(np.arange(36) == 20, 0, -1)
PLANE6 = (10.0 + np.add.outer(np.arange(6.0), np.arange(6.0))).reshape(-1)

DESCENT_REFUSALS = [
    (
        "E1002",
        "no routable cell lies on the domain rim",
        PLANE6[:9],
        {"routable": np.zeros(9, dtype=bool)},
    ),
    ("E1003", "lake_of holds 4 cells, the top 9", PLANE6[:9], {"lake_of": np.full(4, -1)}),
    (
        "E1003",
        r"1 lake cell\(s\) are not routable",
        PLANE6[:9],
        {"lake_of": np.where(np.arange(9) == 4, 0, -1), "routable": np.arange(9) != 4},
    ),
    (
        "E1003",
        "pinned_receiver holds 4 cells, the top 9",
        PLANE6[:9],
        {"pinned_receiver": np.full(4, -1)},
    ),
    (
        "E1003",
        "pinned_receiver must hold integer",
        PLANE6[:9],
        {"pinned_receiver": np.full(9, -1.0)},
    ),
    (
        "E1003",
        "routable holds 4 cells, the top 9",
        PLANE6[:9],
        {"routable": np.ones(4, dtype=bool)},
    ),
    (
        "E1003",
        "outlet cell 0 is off the descended graph",
        PLANE6[:9],
        {"outlet": 0, "routable": np.arange(9) != 0},
    ),
    (
        "E1003",
        "the pins hold a cycle through cell",
        PLANE6,
        {
            "channel": _mask6(A, B, C),
            "pinned_receiver": _pins6(**{f"c{A}": B, f"c{B}": C, f"c{C}": A}),
        },
    ),
    (
        "E1003",
        f"the pins hold a cycle through cell {A}",
        PLANE6,
        {"channel": _mask6(A, B), "pinned_receiver": _pins6(**{f"c{A}": A})},
    ),
    (
        "E1003",
        f"cell {A} is pinned onto a lake cell",
        PLANE6,
        {"channel": _mask6(A), "pinned_receiver": _pins6(**{f"c{A}": 20}), "lake_of": LAKE6},
    ),
    (
        "E1003",
        "cell 20 is a channel cell inside a lake",
        PLANE6,
        {"channel": _mask6(A, 20), "lake_of": LAKE6},
    ),
    (
        "E1003",
        f"cell {A} is pinned to 36, outside",
        PLANE6,
        {"channel": _mask6(A), "pinned_receiver": _pins6(**{f"c{A}": 36})},
    ),
    (
        "E1003",
        f"cell {A} is pinned but is not a channel cell",
        PLANE6,
        {"channel": _mask6(B), "pinned_receiver": _pins6(**{f"c{A}": B})},
    ),
    (
        "E1003",
        f"cell {A} is pinned onto a cell outside the channel",
        PLANE6,
        {"channel": _mask6(A), "pinned_receiver": _pins6(**{f"c{A}": B})},
    ),
    ("E1003", "pinned_receiver needs channel", PLANE6, {"pinned_receiver": _pins6(**{f"c{A}": B})}),
]


@pytest.mark.parametrize(
    ("code", "message", "top", "options"),
    DESCENT_REFUSALS,
    ids=[f"{i}-{row[1][:24]}" for i, row in enumerate(DESCENT_REFUSALS)],
)
def test_build_descent_refuses(code: str, message: str, top: np.ndarray, options: dict) -> None:
    n = top.size
    side = int(np.sqrt(n))
    _, connectivity = quad_mesh(side, side)
    options = {"routable": np.ones(n, dtype=bool), **options}

    with pytest.raises(TerrainError, match=message) as refusal:
        build_descent(top, connectivity, centroids=centres(side, side), **options)

    assert refusal.value.code == code
    assert str(refusal.value).startswith(f"HMPY.{code}: ")


def test_a_basin_and_a_graph_refuse_what_does_not_match() -> None:
    descent = descend("pit_plane")
    off = replace(descent, adjacency=None)
    routable = np.ones(36, dtype=bool)
    routable[0] = False
    off_graph = build_descent(
        PLANE6, quad_mesh(6, 6)[1], centroids=centres(6, 6), routable=routable
    )

    with pytest.raises(TerrainError, match="adjacency of D"):
        descent_basin(off, cell_area_m2=np.ones(36), near=(0.5, 0.5))
    with pytest.raises(TerrainError, match=r"cell_area_m2 holds 3 cells"):
        descent_basin(descent, cell_area_m2=np.ones(3))
    with pytest.raises(TerrainError, match="receivers and 5 surface values"):
        descent_graph(np.zeros(4, dtype=int), np.zeros(5))
    with pytest.raises(TerrainError, match="off the descended graph"):
        drains_to(off_graph, 0)


def test_the_kernels_refuse_what_does_not_match() -> None:
    descent = descend("pit_plane")
    graph = descent.metric.graph
    _, triangle_rows, _ = triangles(2, 2)
    stripe = _stripe()

    with pytest.raises(TerrainError, match="do not have four nodes"):
        shared_node_adjacency(triangle_rows, n_cells=8)
    with pytest.raises(TerrainError, match="target_mask holds 3 cells"):
        downslope_distance_to_mask(descent.metric, np.ones(3, dtype=bool))
    with pytest.raises(TerrainError, match="catchment mask of a per-cell discharge holds no cell"):
        route_release_to_discharge(np.ones(36), graph, catchment_mask=np.zeros(36, dtype=bool))
    with pytest.raises(TerrainError, match="catchment mask holds 3 cells"):
        route_release_to_discharge(np.ones(36), graph, catchment_mask=np.ones(3, dtype=bool))
    with pytest.raises(TerrainError, match="saturation_cap_m"):
        mean_downslope_distance(np.ones(36), np.ones(36, dtype=bool), saturation_cap_m=-1.0)
    with pytest.raises(TerrainError, match="strictly positive"):
        mean_downslope_distance(np.ones(36), np.ones(36, dtype=bool), weights=np.zeros(36))
    with pytest.raises(TerrainError, match="no cell descends to the outlet mask"):
        longest_descent_length(descent.metric, np.zeros(36, dtype=bool))
    with pytest.raises(TerrainError, match="needs the adjacency"):
        resolve_outlet(descent.metric, near=(0.5, 0.5))
    with pytest.raises(TerrainError, match="no finite outlet"):
        fill_depressions_on_graph(np.ones(2), [{1}, {0}], np.zeros(2, dtype=bool))
    with pytest.raises(TerrainError, match="misaligned"):
        read_channel_tree(
            stripe[0],
            Raster(stripe[1].values[:, :5], stripe[1].transform, None, None),
            stripe[2],
            bounds=(0.0, 0.0, 60.0, 30.0),
        )
    tree = read_channel_tree(*stripe, bounds=(0.0, 0.0, 60.0, 30.0))
    with pytest.raises(TerrainError, match="cell numbers have shape"):
        channel_exits(tree, np.zeros((2, 2), dtype=int), n_cells=3)
    exits = channel_exits(tree, _stripe_labels(), n_cells=3)
    with pytest.raises(TerrainError, match="the exits of A hold 3 cells"):
        pin_channel(exits, routable=np.ones(4, dtype=bool), lake_of=np.full(4, -1))


# The oracle: D rebuilt from the stored mesh of a v2 run and compared array by array.
#
# Inputs rebuilt: the connectivity and the centres come from `mesh.npz`, the routable
# columns from `mesh|idomain`, the constant-head seeds, the channel and the pins from the
# stored flags (a pin is the stored receiver of a pinned cell). The solver top is not
# stored, `mesh|topography` is a rounded copy of it on some runs, so the top is the stored
# surface where D did not raise and the stored topography where it did. Lakes are not
# stored and none of these cases has a raised lake cell.

ORACLE_CASES = [
    "example_00/aber_example_00",
    "demo_frozen/demo",
    "cheze_valley/cheze_valley",
    "lake_island/a6_lake_and_wall",
    "regression_mesh_net/mesh_net_island_voronoi",
    "val_calibration/plain_",
    "island_nwt/nwt",
]
STORED = ["receiver", "surface", "base_level", "constant_head", "raised", "channel", "pinned"]


def stored_descent(case: str) -> tuple[Descent, dict[str, np.ndarray], dict[str, np.ndarray]]:
    folder = ORACLE / case
    if not (folder / "fields.npz").exists():
        pytest.skip(f"oracle case {case} is not on this machine")
    fields, mesh = np.load(folder / "fields.npz"), np.load(folder / "mesh.npz")
    stored = {name: fields[f"mesh|descent_{name}"] for name in STORED}
    top = np.where(stored["raised"], fields["mesh|topography"], stored["surface"])
    options = {}
    if stored["channel"].any():
        options = {
            "channel": stored["channel"],
            "pinned_receiver": np.where(stored["pinned"], stored["receiver"], -1),
        }
    descent = build_descent(
        top,
        mesh["connectivity"],
        centroids=mesh["centers"],
        routable=(fields["mesh|idomain"] > 0).any(axis=0),
        base_level=stored["constant_head"],
        **options,
    )
    return descent, stored, {"vertices": mesh["vertices"], "connectivity": mesh["connectivity"]}


@pytest.mark.parametrize("case", ORACLE_CASES)
def test_descent_equals_the_oracle(case: str) -> None:
    descent, stored, _ = stored_descent(case)
    got = {
        "receiver": descent.receiver,
        "surface": descent.surface,
        "base_level": descent.base_level,
        "constant_head": descent.constant_head,
        "raised": descent.raised,
        "channel": descent.channel,
        "pinned": descent.pinned,
    }

    for name in STORED:
        assert got[name].dtype == stored[name].dtype, name
        assert np.array_equal(got[name], stored[name], equal_nan=True), name


def test_the_basin_of_example_00_equals_the_oracle() -> None:
    case = "example_00/aber_example_00"
    descent, stored, mesh = stored_descent(case)
    fields = np.load(ORACLE / case / "fields.npz")
    x = mesh["vertices"][mesh["connectivity"], 0]
    y = mesh["vertices"][mesh["connectivity"], 1]
    areas = 0.5 * np.abs((x * np.roll(y, -1, 1) - np.roll(x, -1, 1) * y).sum(axis=1))

    basin = descent_basin(
        descent,
        cell_area_m2=areas,
        near=(150727.164, 6858066.52),
        within=fields["mesh|catchment_cells"],
    )

    assert basin.outlet == 352 and basin.rule == "near_point"
    assert basin.area_m2 == 2396250.0
    assert np.array_equal(basin.mask, fields["mesh|descent_basin"])
