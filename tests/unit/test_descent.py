"""The laws of the descent D and of the routing graph, on small synthetic meshes.

Each case is a table row built here: a quad or triangle mesh, a hand-made top, and the
options of `build_descent`. The laws checked are the ones the model reads: the flood never
lowers a cell and leaves no closed depression, every receiver descends and reaches an
outlet, the accumulation is the upstream area, the downslope distance is the path length
to the target, and the routed release at the outlet is the sum over its basin.
"""

from __future__ import annotations

import numpy as np
import pytest
from hypothesis import given
from hypothesis import strategies as st

from hydromodpy.errors import TerrainError
from hydromodpy.terrain.dem import Raster
from hydromodpy.terrain.descent import (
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
    longest_descent_length,
    mean_downslope_distance,
    resolve_diagonal_neighbors,
    resolve_outlet,
    route_release_to_discharge,
    shared_node_adjacency,
    upstream_area,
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


# The cases: one synthetic mesh and top per row.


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


def descend(name: str):
    case = CASES[name]()
    options = dict(case["kw"])
    options.setdefault("routable", np.ones(case["top"].size, dtype=bool))
    return build_descent(case["top"], case["mesh"][1], centroids=case["centres"], **options)


def upstream_count(graph, cell: int) -> int:
    """The number of cells whose receiver chain passes through `cell`, by walking each chain."""
    count = 0
    for start in np.flatnonzero(graph.active).tolist():
        current = start
        while current >= 0:
            if current == cell:
                count += 1
                break
            current = int(graph.downstream[current])
    return count


# The flood laws.


FLOOD_CASES = [
    # A line of five cells, one pit at the seed end: each cell ends one step above its donor.
    (
        np.array([0.0, 5.0, 1.0, 5.0, 2.0]),
        [{1}, {0, 2}, {1, 3}, {2, 4}, {3}],
        np.array([1, 0, 0, 0, 0], dtype=bool),
        0.5,
    ),
    # A pit in the middle of a ring: the flood goes around both ways, nothing stays closed.
    (
        np.array([0.0, 4.0, 9.0, 4.0]),
        [{1, 3}, {0, 2}, {1, 3}, {2, 0}],
        np.array([1, 0, 0, 0], dtype=bool),
        0.25,
    ),
    # A cell a hair above the flood level is raised like a cell below it.
    (
        np.array([0.0, 1.0e-3 + 2.0e-10, 5.0]),
        [{1}, {0, 2}, {1}],
        np.array([1, 0, 0], dtype=bool),
        1.0e-3,
    ),
]


@pytest.mark.parametrize(("values", "adjacency", "seeds", "step"), FLOOD_CASES)
def test_the_flood_never_lowers_and_leaves_no_closed_depression(
    values: np.ndarray, adjacency: list[set[int]], seeds: np.ndarray, step: float
) -> None:
    filled, raised = priority_flood(values, adjacency, seeds, step=step)

    finite = np.isfinite(values)
    assert (filled[finite] >= values[finite]).all()  # the flood only raises
    assert np.array_equal(raised, finite & (filled > values))
    for cell in np.flatnonzero(finite & ~seeds).tolist():
        lower = [n for n in adjacency[cell] if filled[n] < filled[cell] - 1e-12]
        assert lower, f"cell {cell} is a closed depression"


def test_the_flood_refuses_a_cell_no_seed_reaches() -> None:
    adjacency = [{1}, {0, 2}, {1, 3}, {2, 4}, {3}]
    pin = np.array([-1, -1, -1, 4, -1])  # cell 3 is entered from cell 4 only, and 4 from 3
    with pytest.raises(TerrainError, match="never reached from a seed") as refusal:
        priority_flood(
            np.arange(5.0),
            adjacency,
            np.array([1, 0, 0, 0, 0], dtype=bool),
            step=0.5,
            pin=pin,
            every_cell=True,
        )
    assert refusal.value.code == "E1002"


@pytest.mark.parametrize(
    ("values", "adjacency", "outlets", "epsilon", "n_filled", "max_fill"),
    [
        (
            np.array([0.0, 3.0, 1.0]),
            [{1}, {0, 2}, {1}],
            np.array([1, 0, 0], dtype=bool),
            0.25,
            1,
            2.25,
        ),
        (
            np.array([2.0, 1.0, 0.0]),
            [{1}, {0, 2}, {1}],
            np.array([0, 0, 1], dtype=bool),
            0.1,
            0,
            0.0,
        ),
    ],
    ids=["pit raised to the spill level", "an already draining chain is left alone"],
)
def test_filling_reports_what_it_raised(
    values: np.ndarray,
    adjacency: list[set[int]],
    outlets: np.ndarray,
    epsilon: float,
    n_filled: int,
    max_fill: float,
) -> None:
    report = fill_depressions_on_graph(values, adjacency, outlets, epsilon=epsilon)

    assert report.n_filled == n_filled
    assert report.max_fill == pytest.approx(max_fill)
    assert (report.surface >= values).all()
    assert report.n_filled == int(np.count_nonzero(report.surface > values))


def test_filling_refuses_an_empty_outlet_mask() -> None:
    with pytest.raises(TerrainError, match="no finite outlet") as refusal:
        fill_depressions_on_graph(np.ones(2), [{1}, {0}], np.zeros(2, dtype=bool))
    assert refusal.value.code == "E1003"


# The descent laws, one row per case.


@pytest.mark.parametrize("name", list(CASES))
def test_the_descent_never_lowers_and_every_receiver_descends_to_an_outlet(name: str) -> None:
    case = CASES[name]()
    descent = descend(name)
    active = descent.metric.graph.active
    on_graph = active

    assert np.isnan(descent.surface[~on_graph]).all()
    assert (descent.surface[on_graph] >= case["top"][on_graph] - 1e-12).all()
    assert np.array_equal(descent.raised, on_graph & (descent.surface > case["top"]))

    receiver = descent.receiver
    interior = on_graph & ~descent.base_level
    assert (receiver[interior] >= 0).all()  # no cell of the interior is left without a way down
    donors = np.flatnonzero(receiver >= 0)
    assert (
        descent.surface[receiver[donors]] < descent.surface[donors]
    ).all()  # every link descends
    for start in np.flatnonzero(on_graph).tolist():
        walk, cell = {start}, start
        while receiver[cell] >= 0:  # a chain always ends at an outlet
            cell = int(receiver[cell])
            assert cell not in walk, "the receiver chain cycles"
            walk.add(cell)


@pytest.mark.parametrize("name", list(CASES))
def test_the_accumulation_is_the_upstream_area(name: str) -> None:
    descent = descend(name)
    graph = descent.metric.graph
    ones = np.ones(graph.active.size)

    accumulated = accumulate_on_downhill_graph(graph, ones)

    for cell in np.flatnonzero(graph.active).tolist():
        assert accumulated[cell] == upstream_count(graph, cell)
    outlets = graph.active & (graph.downstream < 0)
    assert accumulated[outlets].sum() == graph.active.sum()  # the basins partition the domain


@pytest.mark.parametrize("name", list(CASES))
def test_the_routed_release_at_the_outlet_is_the_basin_sum(name: str) -> None:
    descent = descend(name)
    graph = descent.metric.graph
    n = graph.active.size
    rng = np.random.default_rng(11)
    release = rng.uniform(0.0, 5.0, n)
    areas = np.full(n, 4.0)

    outlet = resolve_outlet(descent.metric, cell_area_m2=areas)
    basin = drains_to(descent, outlet)
    routed = route_release_to_discharge(release, graph, catchment_mask=basin)

    assert routed[outlet] == pytest.approx(release[basin & graph.active].sum())
    assert (routed[~basin] == 0.0).all()
    area = upstream_area(areas, graph, catchment_mask=basin)
    assert area.m2[outlet] == pytest.approx(areas[basin & graph.active].sum())
    assert area.largest_drainable_share == pytest.approx(1.0)


@pytest.mark.parametrize("name", list(CASES))
def test_the_downslope_distance_is_the_path_length_to_the_target(name: str) -> None:
    descent = descend(name)
    metric = descent.metric
    graph = metric.graph
    outlet = resolve_outlet(metric, cell_area_m2=np.ones(graph.active.size))
    target = np.zeros(graph.active.size, dtype=bool)
    target[outlet] = True

    distance = downslope_distance_to_mask(metric, target)

    assert distance[outlet] == 0.0
    assert np.isnan(distance[~graph.active]).all()
    reached = np.isfinite(distance)
    assert np.array_equal(reached & graph.active, drains_to(descent, outlet))
    for cell in np.flatnonzero(graph.active & (graph.downstream >= 0)).tolist():
        receiver = int(graph.downstream[cell])
        if np.isfinite(distance[receiver]):
            assert distance[cell] == pytest.approx(metric.edge_length[cell] + distance[receiver])
        else:
            assert np.isinf(distance[cell])
    assert longest_descent_length(metric, target) == pytest.approx(distance[reached].max())

    support = np.ones(graph.active.size, dtype=bool)
    summary = mean_downslope_distance(distance, support, saturation_cap_m=1000.0)
    assert summary.n_support == int(support.sum())
    assert summary.n_reached == int((reached & support).sum())
    assert summary.n_unreachable == int((np.isinf(distance) & support).sum())
    assert summary.n_undefined == int((np.isnan(distance) & support).sum())
    assert summary.mean_m == pytest.approx(
        np.nanmean(np.where(np.isinf(distance), 1000.0, distance)[support])
    )


def test_the_top_array_is_left_as_it_was() -> None:
    case = pit_plane()
    before = case["top"].copy()

    descend("pit_plane")

    assert np.array_equal(case["top"], before)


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
    graph = descent.metric.graph
    accumulated = accumulate_on_downhill_graph(graph, np.ones(n * n))

    outlets = graph.active & (descent.receiver < 0)
    assert accumulated[outlets].sum() == n * n
    assert descent.receiver[head_cell] >= 0  # the constant head still descends
    assert stopping_receiver(descent)[head_cell] == -1  # but a walk stops there
    assert np.all(stopping_receiver(descent)[descent.constant_head] == -1)


def test_the_pins_hold_the_channel_where_the_top_climbs() -> None:
    descent = descend("channel_sill")
    sill = 4 * 7 + 3

    walk = [sill]
    while descent.receiver[walk[-1]] >= 0:
        walk.append(int(descent.receiver[walk[-1]]))

    assert descent.pinned[walk[:-1]].all()  # the walk follows the pins up the sill
    assert np.all(np.diff(descent.surface[walk]) < 0)  # and still descends
    assert descent.n_pinned_raised == int(np.count_nonzero(descent.raised & descent.pinned))


def test_the_dam_foot_drops_a_lake_cell() -> None:
    descent = descend("lake_valley")

    feet = dam_foot_cells(descent, {"a": 3 * 14 + 4, "b": 3 * 14 + 7, "c": 3 * 14 + 4})

    assert feet.dtype == np.int64
    assert feet.tolist() == [3 * 14 + 4]  # the lake toe is dropped, the rest sorted and unique


# The basin.


def test_seeded_at_the_outlet_the_basin_is_the_whole_domain() -> None:
    case = seeded_at_outlet()
    outlet = case["kw"]["outlet"]
    descent = descend("outlet_seed")
    areas = np.full(36, 2.0)

    basin = descent_basin(descent, cell_area_m2=areas, near=tuple(case["centres"][outlet]))

    assert basin.outlet == outlet and basin.rule == "near_point" and basin.is_catchment
    assert basin.mask.all()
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
    assert largest.area_m2 == pytest.approx(areas[largest.mask].sum())


def test_without_adjacency_keeps_the_rest() -> None:
    descent = descend("pit_plane")

    light = without_adjacency(descent)

    assert light.adjacency is None
    assert np.array_equal(light.receiver, descent.receiver)


def test_the_stored_arrays_give_the_graph_back() -> None:
    descent = descend("pit_plane")

    graph = descent_graph(descent.receiver, descent.surface)

    assert np.array_equal(graph.downstream, descent.receiver)
    assert np.array_equal(graph.active, descent.metric.graph.active)
    ones = np.ones(graph.active.size)
    assert np.array_equal(
        accumulate_on_downhill_graph(graph, ones),
        accumulate_on_downhill_graph(descent.metric.graph, ones),
    )


def test_a_stored_mesh_rebuilds_the_plain_flood() -> None:
    case = pit_plane()
    vertices, connectivity = case["mesh"]

    rebuilt = descent_from_stored_mesh(case["top"], connectivity, vertices)
    direct = build_descent(
        case["top"],
        connectivity,
        centroids=centres(6, 6),
        routable=np.ones(36, dtype=bool),
    )

    assert np.array_equal(rebuilt.receiver, direct.receiver)
    assert np.array_equal(rebuilt.surface, direct.surface)
    assert not rebuilt.constant_head.any() and not rebuilt.channel.any()


# The kernels.


def test_the_steepest_descent_takes_the_drop_per_metre_and_ties_to_the_lowest_id() -> None:
    top = np.array([5.0, 4.0, 4.0, 1.0])  # cell 0 sees cells 1 and 2 at the same drop
    adjacency = [{1, 2}, {0, 3}, {0, 3}, {1, 2}]
    centroids = np.array([[0.0, 0.0], [1.0, 0.0], [0.0, 1.0], [1.0, 1.0]])

    graph = build_downhill_graph(
        top, np.zeros((4, 4), dtype=int), centroids=centroids, adjacency=adjacency
    )

    assert graph.downstream.tolist() == [1, 3, 3, -1]
    assert graph.order.tolist()[0] == 0


@pytest.mark.parametrize(
    ("mesh", "n_cells", "d8", "face"),
    [
        (quad_mesh(3, 3)[1], 9, [3, 5, 3, 5, 8, 5, 3, 5, 3], [2, 3, 2, 3, 4, 3, 2, 3, 2]),
    ],
    ids=["quad"],
)
def test_the_adjacency_kernels(mesh, n_cells: int, d8: list, face: list) -> None:
    by_node = shared_node_adjacency(mesh, n_cells=n_cells)
    by_face = cell_adjacency_from_face_connectivity(mesh, n_cells=n_cells)

    assert [len(cells) for cells in by_node] == d8
    assert [len(cells) for cells in by_face] == face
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


# The channel tree A on the mesh.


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


# Refusals: one row per refusal, the error class and its code.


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
    ids=[f"{i}-{row[1][:28]}" for i, row in enumerate(DESCENT_REFUSALS)],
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


def test_the_basin_and_the_kernels_refuse_what_does_not_match() -> None:
    descent = descend("pit_plane")
    graph = descent.metric.graph
    _, triangle_rows, _ = triangles(2, 2)
    off_graph = build_descent(
        PLANE6, quad_mesh(6, 6)[1], centroids=centres(6, 6), routable=np.arange(36) != 0
    )

    with pytest.raises(TerrainError, match="adjacency of D"):
        descent_basin(without_adjacency(descent), cell_area_m2=np.ones(36), near=(0.5, 0.5))
    with pytest.raises(TerrainError, match="cell_area_m2 holds 3 cells"):
        descent_basin(descent, cell_area_m2=np.ones(3))
    with pytest.raises(TerrainError, match="receivers and 5 surface values"):
        descent_graph(np.zeros(4, dtype=int), np.zeros(5))
    with pytest.raises(TerrainError, match="off the descended graph"):
        drains_to(off_graph, 0)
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
    with pytest.raises(TerrainError, match="misaligned"):
        read_channel_tree(
            _stripe()[0],
            Raster(_stripe()[1].values[:, :5], _stripe()[1].transform, None, None),
            _stripe()[2],
            bounds=(0.0, 0.0, 60.0, 30.0),
        )
    tree = read_channel_tree(*_stripe(), bounds=(0.0, 0.0, 60.0, 30.0))
    with pytest.raises(TerrainError, match="cell numbers have shape"):
        channel_exits(tree, np.zeros((2, 2), dtype=int), n_cells=3)
    exits = channel_exits(tree, _stripe_labels(), n_cells=3)
    with pytest.raises(TerrainError, match="the exits of A hold 3 cells"):
        pin_channel(exits, routable=np.ones(4, dtype=bool), lake_of=np.full(4, -1))


# A property over random meshes: the descent laws hold whatever the top.


@given(data=st.data())
def test_the_descent_laws_hold_on_a_random_mesh(data) -> None:
    n = data.draw(st.integers(2, 6))
    n_cells = n * n
    top = np.round(
        np.asarray(data.draw(st.lists(st.floats(0.0, 50.0), min_size=n_cells, max_size=n_cells))), 3
    )
    routable = np.asarray(data.draw(st.lists(st.booleans(), min_size=n_cells, max_size=n_cells)))
    rim = np.zeros(n_cells, dtype=bool)
    rim[:n] = rim[-n:] = True
    rim[::n] = rim[n - 1 :: n] = True
    routable |= rim  # a flood needs a seed on the rim

    _, connectivity = quad_mesh(n, n)
    descent = build_descent(top, connectivity, centroids=centres(n, n), routable=routable)
    graph = descent.metric.graph
    on_graph = graph.active

    assert (descent.surface[on_graph] >= top[on_graph] - 1e-12).all()
    interior = on_graph & ~descent.base_level
    assert (descent.receiver[interior] >= 0).all()
    donors = np.flatnonzero(descent.receiver >= 0)
    assert (descent.surface[descent.receiver[donors]] < descent.surface[donors]).all()
