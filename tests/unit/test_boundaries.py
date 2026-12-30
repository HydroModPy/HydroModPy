"""Boundary conditions: the cell kernels, the drain conductance law C = K A / b, the sea rule.

The grids are small quad meshes built here. The drain conductance follows the DRN package
of MODFLOW 6: Q = C (h - elev) while h > elev, C = K A / b when no conductance is set.
"""

from __future__ import annotations

import dataclasses
import itertools
from pathlib import Path

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from hydromodpy.errors import ConfigError, SolverError
from hydromodpy.grid import Chain, Grid, amend, box_side_of_edges, geometry
from hydromodpy.mesh.families import stack_faces
from hydromodpy.model.boundaries import (
    TRAITS,
    BoundaryOptions,
    DrainOptions,
    FixedHead,
    GeneralHead,
    active_layer_cells,
    build_boundaries,
    check_heads_above_bottom,
    drain_conductance,
    drain_rows,
    head_series,
    merge_fixed_heads,
    ocean_mask,
    support_cells,
)
from hydromodpy.model.column import Column
from hydromodpy.time import TimeAxis, axis

CRS = "EPSG:2154"


def quads(nrow=2, ncol=3, dx=10.0, dy=20.0) -> Grid:
    nodes = [(i * dx, (nrow - j) * dy) for j in range(nrow + 1) for i in range(ncol + 1)]
    cells = []
    for r in range(nrow):
        for c in range(ncol):
            nw = r * (ncol + 1) + c
            cells.append([nw, nw + 1, nw + ncol + 2, nw + ncol + 1])
    vertices, cells = np.array(nodes, dtype=float), np.array(cells, dtype=np.int64)
    return Grid(
        vertices=vertices,
        cells=cells,
        centres=vertices[cells].mean(axis=1),
        engine="regular",
        shape=(nrow, ncol),
        crs=CRS,
    )


def with_sides(grid: Grid, rivers: tuple[int, ...] = ()) -> Grid:
    """The grid with its four `boundary:<side>` families and one river chain."""
    geo = geometry(grid)
    outer = np.flatnonzero(geo.edge_cells[:, 1] < 0)
    pairs, owner = geo.edge_nodes[outer], geo.edge_cells[outer, 0]
    side = box_side_of_edges(grid.vertices, pairs[:, 0], pairs[:, 1])
    families = []
    for index, name in enumerate(("west", "east", "south", "north")):
        on = side == index
        families.append(
            (
                f"boundary:{name}",
                {
                    "cell_a": owner[on],
                    "cell_b": np.full(int(on.sum()), -1),
                    "node_a": pairs[on, 0],
                    "node_b": pairs[on, 1],
                },
            )
        )
    chains = (Chain("rivers", 0, np.asarray(rivers, dtype=np.int64)),) if rivers else ()
    return amend(grid, faces=stack_faces(families), chains=chains)


TOP = np.array([10.0, 11.0, 12.0, 13.0, 14.0, 15.0])


def column() -> Column:
    botm = np.vstack([TOP - 5.0, TOP - 10.0])
    idomain = np.ones((2, 6), dtype=np.int32)
    idomain[0, 4] = 0  # cell 4 is pass-through on its top layer
    return Column(ground=TOP, top=TOP, botm=botm, idomain=idomain)


def k() -> np.ndarray:
    return np.vstack([np.full(6, 1e-5), np.full(6, 2e-5)])


def bc(**over) -> BoundaryOptions:
    return BoundaryOptions.model_validate({"value": 0.0} | over)


def two_periods() -> TimeAxis:
    return axis("2003-01-01", "2003-03-01", 30, "day")


# -- the series of a head and of a conductance ------------------------------------------------------


def test_a_head_is_read_with_its_unit():
    time = two_periods()
    assert head_series(bc(value=2.0, unit="cm"), time, Path(".")).tolist() == [0.02, 0.02]
    assert head_series(bc(value="2 cm"), time, Path(".")).tolist() == [0.02, 0.02]
    listed = BoundaryOptions.model_validate({"values": [1.0, 2.0]})
    assert head_series(listed, time, Path(".")).tolist() == [1.0, 2.0]


def test_a_drain_without_a_conductance_reads_zero_everywhere():
    assert drain_conductance(DrainOptions(), two_periods(), Path(".")).tolist() == [0.0, 0.0]
    written = DrainOptions.model_validate("86.4 m2/day")  # 86.4 m2 per 86400 s = 1e-3 m2/s
    assert drain_conductance(written, two_periods(), Path(".")).tolist() == [1e-3, 1e-3]


# -- the support cells, layers, sea mask -----------------------------------------------------------


def test_side_cells_on_any_mesh():
    grid = with_sides(quads())
    assert support_cells(grid, "west", bc()).tolist() == [0, 3]
    assert support_cells(grid, "east", bc()).tolist() == [2, 5]
    assert support_cells(grid, "south", bc()).tolist() == [3, 4, 5]
    assert support_cells(grid, "north", bc()).tolist() == [0, 1, 2]


def test_named_cells_from_the_river_chain():
    grid = with_sides(quads(), rivers=(1, 4))
    assert support_cells(grid, "channel", bc(cells="stream")).tolist() == [1, 4]


def test_active_layer_cells_layer_major():
    layers, cells = active_layer_cells(column().idomain, np.arange(6))
    assert layers.tolist() == [0, 0, 0, 0, 0, 1, 1, 1, 1, 1, 1]
    assert cells.tolist() == [0, 1, 2, 3, 5, 0, 1, 2, 3, 4, 5]


def test_ocean_mask_uses_the_max_of_the_series_and_skips_the_mask():
    ground = np.array([1.0, 2.0, 3.0, 4.0, 5.0, 6.0])
    dem_mask = np.array([True, False, False, False, False, False])
    got = ocean_mask(ground, dem_mask, np.array([0.0, 5.0, 3.0]))
    assert got.tolist() == [False, True, True, True, True, False]


# -- the merge of the fixed heads: one row per cell, held by the most physical claimant --------------


def _fixed(name, where, cells, heads, layer=0):
    """One fixed head on `cells` of `layer`, `heads` shaped (nper, n)."""
    cells = np.atleast_1d(np.asarray(cells, dtype=np.int64))
    head = np.asarray(heads, dtype=float)
    assert head.shape == (2, cells.size)
    return FixedHead(name, where, np.full(cells.size, layer, dtype=np.int64), cells, head)


MERGE = [
    pytest.param(
        (
            _fixed("ocean", "top", [0], [[0.5], [0.6]]),
            _fixed("west", "west", [0], [[8.0], [8.0]]),
        ),
        [0],
        [[0.5], [0.6]],
        ["ocean"],
        id="sea over a side",
    ),
    pytest.param(
        (
            _fixed("channel", "top", [1], [[9.0], [9.0]]),
            _fixed("west", "west", [1], [[8.0], [8.0]]),
        ),
        [1],
        [[9.0], [9.0]],
        ["channel"],
        id="named cells over a side",
    ),
    pytest.param(
        (
            _fixed("channel", "top", [2], [[9.0], [9.0]]),
            _fixed("ocean", "top", [2], [[0.5], [0.5]]),
        ),
        [2],
        [[0.5], [0.5]],
        ["ocean"],
        id="sea over named cells",
    ),
    pytest.param(
        (
            _fixed("south", "south", [0], [[6.0], [6.0]]),
            _fixed("west", "west", [0], [[8.0], [8.0]]),
        ),
        [0],
        [[6.0], [6.0]],
        ["south"],
        id="a corner goes to the later side of SIDE_ORDER",
    ),
    pytest.param(
        (
            _fixed("ocean", "top", [1, 2], [[5.0, 6.0], [5.0, 6.0]]),
            _fixed("west", "west", [2], [[9.0], [9.0]]),
        ),
        [2, 1],  # one row per cell, in the order the claimants are applied
        [[6.0, 5.0], [6.0, 5.0]],
        ["ocean", "ocean"],
        id="one row per cell",
    ),
]


@pytest.mark.parametrize(("boundaries", "cells", "head", "holder"), MERGE)
def test_merge_fixed_heads(boundaries, cells, head, holder):
    merged = merge_fixed_heads(boundaries, nper=2)
    assert merged is not None
    assert merged.cells.tolist() == cells
    assert merged.head.tolist() == head
    assert merged.boundary.tolist() == holder


def test_merge_fixed_heads_of_nothing_is_none():
    assert merge_fixed_heads((), nper=2) is None


_RANK = {"west": 0, "east": 1, "north": 2, "south": 3, "channel": 4, "ocean": 5}
"""The claim order of the merge, restated here as the law the property checks."""


@settings(max_examples=50, deadline=None)
@given(
    order=st.sampled_from([tuple(p) for p in itertools.permutations(range(4))]),
    cell_of=st.lists(st.integers(0, 3), min_size=4, max_size=4),
    head_of=st.lists(st.floats(min_value=-5.0, max_value=30.0), min_size=4, max_size=4),
)
def test_the_merged_head_is_the_most_physical_claimant_whatever_the_order(order, cell_of, head_of):
    candidates = ("ocean", "channel", "west", "south")
    boundaries = [
        _fixed(
            name,
            "top" if name in ("ocean", "channel") else "west",
            [cell_of[i]],
            [[head_of[i]], [head_of[i] + 1.0]],
        )
        for i, name in enumerate(candidates)
    ]
    merged = merge_fixed_heads(tuple(boundaries[i] for i in order), nper=2)
    assert merged is not None
    assert merged.layers.size == len(set(cell_of))  # one row per cell
    for i in range(merged.layers.size):
        cell = int(merged.cells[i])
        claimants = [j for j in range(4) if cell_of[j] == cell]
        winner = max(claimants, key=lambda j: _RANK[candidates[j]])
        assert merged.boundary[i] == candidates[winner]
        assert merged.head[:, i].tolist() == [head_of[winner], head_of[winner] + 1.0]


# -- the drain rows: C = K A / b ------------------------------------------------------------------


def _drain(series, dem=None, ocean=None, drop=None, sink=None, **table):
    z = np.zeros(6, bool)
    return drain_rows(
        with_sides(quads()),
        column(),
        k(),
        np.asarray(series, dtype=float),
        DrainOptions(**table),
        z if dem is None else dem,
        z if ocean is None else ocean,
        z if drop is None else drop,
        sink,
    )


def test_drain_rows_derive_the_conductance_from_k():
    got = _drain([0.0])
    assert got.layers.tolist() == [0, 0, 0, 0, 1, 0]
    assert np.array_equal(got.cells, np.arange(6))
    # the drain sits on the ground surface, the top active cell of each column
    assert got.elevation.tolist() == [10.0, 11.0, 12.0, 13.0, 9.0, 15.0]
    # C = K A / b with A = dx * dy = 200 m2 and b = 1 m: K = 1e-5 gives 0.002 m2/s
    assert got.conductance.tolist() == [0.002, 0.002, 0.002, 0.002, 0.004, 0.002]
    assert got.periods is None


def test_drain_rows_configured_value_floor_and_band():
    got = _drain([2.9e-3], band_depth=2.0)
    # the band sits in the middle of its 2 m depth and its conductance is C * b / band,
    # a set value as well as a derived one: 0.0029 * 1 / 2 here
    assert got.elevation.tolist() == [9.0, 10.0, 11.0, 12.0, 8.0, 14.0]
    assert got.conductance.tolist() == [0.00145] * 6


def test_drain_rows_drop_mask_and_sink_zero():
    drop = np.zeros(6, bool)
    drop[[1, 3]] = True
    sink = np.zeros(6, bool)
    sink[2] = True
    got = _drain([0.0], skip_depressions=True, drop=drop, sink=sink)
    assert got.cells.tolist() == [0, 2, 4, 5]
    assert got.conductance.tolist() == [0.002, 0.0, 0.004, 0.002]


def test_a_drain_on_a_side_keeps_that_side_only():
    assert _drain([0.0], cells="west").cells.tolist() == [0, 3]


def test_drain_rows_emit_a_period_only_when_the_value_changes():
    got = _drain([0.0, 0.0, 2.9e-3, 2.9e-3])
    assert got.periods.tolist() == [0, 2]
    assert got.conductance.shape == (2, 6)
    assert got.conductance[1].tolist() == [0.0029] * 6


@given(
    k_value=st.floats(min_value=1e-8, max_value=1e-2), area=st.floats(min_value=1.0, max_value=1e4)
)
def test_drain_conductance_is_positive_and_linear_in_k_and_area(k_value, area):
    # C = K A / b: positive, linear in K and in the cell area A, with b = 2 m here
    def conductance(k, cell_area):
        grid = quads(1, 1, dx=cell_area**0.5, dy=cell_area**0.5)  # one cell of area cell_area
        col = Column(
            ground=np.array([10.0]),
            top=np.array([10.0]),
            botm=np.array([[5.0]]),
            idomain=np.ones((1, 1), dtype=np.int32),
        )
        z = np.zeros(1, bool)
        table = DrainOptions(bed_thickness=2.0)
        got = drain_rows(grid, col, np.array([k]), np.array([0.0]), table, z, z, z, None)
        return float(got.conductance[0])

    base = conductance(k_value, area)
    assert base > 0.0
    assert conductance(3.0 * k_value, area) == pytest.approx(3.0 * base, rel=1e-12)
    assert conductance(k_value, 2.0 * area) == pytest.approx(2.0 * base, rel=1e-12)


@pytest.mark.parametrize(
    ("written", "conductance", "band"),
    [
        pytest.param({}, None, 0.0, id="true"),
        pytest.param({"band_depth": "200 cm"}, None, 2.0, id="table"),
        pytest.param("1e-3", 1e-3, 0.0, id="a conductance"),
        pytest.param({"values": [1e-3, 2e-3]}, [1e-3, 2e-3], 0.0, id="a series"),
    ],
)
def test_the_ways_of_writing_a_drain(written, conductance, band):
    drain = DrainOptions.model_validate(True if written == {} else written)
    assert drain.band_depth == band
    if conductance is None:
        assert drain.conductance is None
    elif isinstance(conductance, list):
        assert drain.conductance.values == conductance
    else:
        assert drain.conductance.value in (conductance, "1e-3")


# -- the heads-above-bottom refusal -----------------------------------------------------------------


def test_heads_below_the_bottom_are_refused():
    grid = with_sides(quads())
    heads = (FixedHead("west", "west", np.array([0, 1]), np.array([0, 3]), np.array([[1.0, 2.0]])),)
    with pytest.raises(SolverError) as raised:
        check_heads_above_bottom(grid, column(), heads)
    assert raised.value.code == "E405"


def test_heads_above_the_bottom_pass():
    grid = with_sides(quads())
    heads = (FixedHead("ocean", "top", np.array([0]), np.array([0]), np.array([[50.0]])),)
    check_heads_above_bottom(grid, column(), heads)


# -- build_boundaries on the small grid -------------------------------------------------------------


def test_build_boundaries_sides_named_cells_and_drain():
    grid = with_sides(quads(), rivers=(1, 4))
    bcs = {"west": bc(value=8.0), "channel": bc(value=9.0, cells="stream")}
    out = build_boundaries(bcs, grid, TOP, k(), DrainOptions(), column=column())
    assert [type(b).__name__ for b in out] == ["FixedHead", "FixedHead", "Drain"]
    channel, west, drain = out
    assert channel.where == "top"
    # cell 4 is pass-through on its top layer, so only layer 1 carries it
    assert channel.layers.tolist() == [0, 1, 1]
    assert channel.cells.tolist() == [1, 1, 4]
    assert channel.head.tolist() == [[9.0] * 3]
    assert west.where == "west"
    assert west.layers.tolist() == [0, 0, 1, 1]
    assert west.cells.tolist() == [0, 3, 0, 3]
    assert west.head.tolist() == [[8.0] * 4]
    assert drain.cells.tolist() == [0, 2, 3, 5]  # the named cells 1 and 4 are not drained
    assert drain.elevation.tolist() == [10.0, 12.0, 13.0, 15.0]


def test_a_conductance_makes_a_general_head_shared_by_the_layers():
    grid = with_sides(quads(), rivers=(1, 4))
    thin = column()
    thin = dataclasses.replace(thin, botm=np.vstack([TOP - 2.0, TOP - 10.0]))
    bcs = {
        "west": bc(value=15.0, conductance="1e-3 m2/s"),
        "channel": bc(value=15.0, cells="stream", conductance=2e-3),
    }
    channel, west, drain = build_boundaries(bcs, grid, TOP, k(), DrainOptions(), column=thin)
    assert isinstance(west, GeneralHead) and isinstance(channel, GeneralHead)
    np.testing.assert_allclose(west.conductance, [2e-4, 2e-4, 8e-4, 8e-4])  # 2 m then 8 m
    # cell 4 has one active layer, which takes the whole conductance
    assert channel.cells.tolist() == [1, 1, 4]
    np.testing.assert_allclose(channel.conductance, [4e-4, 1.6e-3, 2e-3])
    assert channel.head.tolist() == [[15.0] * 3]
    assert drain.cells.tolist() == [0, 1, 2, 3, 4, 5]  # no cell is held, so all are drained


def test_build_boundaries_ocean_and_dem_mask():
    grid = with_sides(quads())
    ground = np.array([1.0, 2.0, 3.0, 4.0, 5.0, 6.0])
    dem_mask = np.zeros(6, bool)
    dem_mask[0] = True
    col = Column(
        ground=ground,
        top=ground,
        botm=np.vstack([ground - 5.0, ground - 10.0]),
        idomain=np.ones((2, 6), dtype=np.int32),
    )
    out = build_boundaries(
        {"ocean": bc(value=3.0)}, grid, ground, k(), column=col, dem_mask=dem_mask
    )
    (sea,) = out
    assert sea.where == "top"
    assert sea.cells.tolist() == [1, 2, 1, 2]  # cell 0 is masked, cells 3+ are above the sea level


def test_without_boundaries_nor_drain_nothing_is_built():
    assert build_boundaries({}, with_sides(quads()), TOP, k(), column=column()) == ()


@pytest.mark.parametrize(
    ("name", "written", "static"),
    [
        pytest.param("west", 8.0, True, id="one value holds the side"),
        pytest.param("west", [8.0], False, id="a list is one value per period"),
        pytest.param("ocean", 3.0, False, id="only a side is held"),
    ],
)
def test_a_side_written_once_is_held_for_the_whole_run(name, written, static):
    grid = with_sides(quads())
    bcs = {name: BoundaryOptions.model_validate(written)}
    (head,) = build_boundaries(bcs, grid, TOP, k(), column=column())
    assert head.static is static


# -- the traits --------------------------------------------------------------------------------------


def test_boundary_traits_read_the_model_tables():
    bcs = {"ocean": bc()}
    assert TRAITS["ocean"][1](bcs) is True
    assert TRAITS["west"][1](bcs) is False
    assert TRAITS["ocean"][0] == "model.boundaries"
    assert TRAITS["drain"][0] == "model.drain"


@pytest.mark.parametrize(
    "key", ["skip_depressions", "band_depth", "bed_thickness", "floor", "cells"], ids=str
)
def test_a_drain_trait_is_a_key_that_differs_from_its_default(key):
    name = key if key == "skip_depressions" else f"drain_{key}"
    values = {"skip_depressions": True, "band_depth": 2.0, "bed_thickness": 0.5, "floor": 1e-10}
    values["cells"] = "west"
    assert TRAITS[name][1](DrainOptions()) is False
    assert TRAITS[name][1](DrainOptions(**{key: values[key]})) is True
    assert TRAITS[name][1](None) is False


@pytest.mark.parametrize(
    ("widths", "written", "said"), [([10, 100], 1.0, 1), ([10, 15], 1.0, 0), ([10, 100], 0.0, 0)]
)
def test_one_conductance_on_unequal_cells_is_said(widths, written, said, recwarn):
    x = np.concatenate([[0.0], np.cumsum(widths)])
    vertices = np.array([(a, y) for y in (10.0, 0.0) for a in x])
    grid = Grid(
        vertices=vertices,
        cells=np.array([[0, 1, 4, 3], [1, 2, 5, 4]]),
        centres=np.column_stack([(x[:-1] + x[1:]) / 2, [5.0, 5.0]]),
        engine="regular",
        shape=(1, 2),
        crs=CRS,
    )
    ground, none = np.full(2, 10.0), np.zeros(2, bool)
    col = Column(ground=ground, top=ground, botm=np.zeros((1, 2)), idomain=np.ones((1, 2), int))
    k, series = np.full((1, 2), 1e-4), np.array([written])
    drain_rows(grid, col, k, series, DrainOptions(), none, none, none, None)
    assert len([w for w in recwarn if "10 times more per m2" in str(w.message)]) == said
