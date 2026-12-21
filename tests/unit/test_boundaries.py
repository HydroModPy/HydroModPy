"""Boundary conditions: the cell kernels, the drain conductance law C = K A / b, the sea rule.

The grids are small quad meshes built here. The drain conductance follows the DRN package
of MODFLOW 6: Q = C (h - elev) while h > elev, C = K A / b when no conductance is set.
"""

from __future__ import annotations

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
    BOUNDARIES,
    TRAITS,
    BoundaryOptions,
    Drain,
    DrainRule,
    FixedHead,
    active_layer_cells,
    build_boundaries,
    check_heads_above_bottom,
    conductance_series,
    drain_rows,
    head_series,
    merge_fixed_heads,
    ocean_mask,
    period_series,
    support_cells,
)
from hydromodpy.model.column import Column, top_active_layer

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
    payload = {"enabled": True, "id": "ocean", "value": 0.0}
    payload.update(over)
    return BoundaryOptions.model_validate(payload)


# -- period_series, the per-period broadcast ------------------------------------------------------

SERIES = [
    pytest.param(5.0, 3, [5.0, 5.0, 5.0], id="scalar repeats"),
    pytest.param([7.0], 3, [7.0, 7.0, 7.0], id="one value repeats"),
    pytest.param([1.0, 2.0, 3.0], 3, [1.0, 2.0, 3.0], id="one per period"),
]


@pytest.mark.parametrize(("value", "nper", "want"), SERIES)
def test_period_series(value, nper, want):
    assert np.array_equal(period_series(value, nper, "x"), np.asarray(want))


def test_period_series_refusals():
    with pytest.raises(ValueError, match="length \\(2\\) must be 1 or match nper \\(3\\)"):
        period_series([1.0, 2.0], 3, "x")
    # one period and a list of several values is a length mismatch, not a head to pick
    with pytest.raises(ValueError, match="length \\(3\\) must be 1 or match nper \\(1\\)"):
        period_series([1.0, 2.0, 3.0], 1, "x")
    with pytest.raises(ValueError, match="cannot be empty"):
        period_series([], 3, "x")
    with pytest.raises(ValueError, match="must be numeric or a sequence"):
        period_series("5 m", 3, "x")


def test_head_series_converts_units():
    got = head_series(bc(value=2.0, units="cm"), 2, None, Path("."))
    assert np.array_equal(got, np.array([0.02, 0.02]))


def test_conductance_series_defaults_to_m2_per_s():
    got = conductance_series(BoundaryOptions.model_validate({"enabled": True, "id": "drainage"}), 2)
    assert np.array_equal(got, np.zeros(2))  # no value lands on 0.0 = derive from K


# -- the support cells, layers, sea mask -----------------------------------------------------------


def test_side_cells_on_any_mesh():
    grid = with_sides(quads())
    assert support_cells(grid, bc(id="west_side", application_domain="west side")).tolist() == [
        0,
        3,
    ]
    assert support_cells(grid, bc(id="east_side", application_domain="east side")).tolist() == [
        2,
        5,
    ]
    assert support_cells(grid, bc(id="south_side", application_domain="south side")).tolist() == [
        3,
        4,
        5,
    ]
    assert support_cells(grid, bc(id="north_side", application_domain="north side")).tolist() == [
        0,
        1,
        2,
    ]


def test_stream_cells_from_the_river_chain():
    grid = with_sides(quads(), rivers=(1, 4))
    assert support_cells(grid, bc(id="stream", application_domain="top")).tolist() == [1, 4]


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
            _fixed("west_side", "west", [0], [[8.0], [8.0]]),
        ),
        [0],
        [[0.5], [0.6]],
        ["ocean"],
        id="sea over a side",
    ),
    pytest.param(
        (
            _fixed("stream", "top", [1], [[9.0], [9.0]]),
            _fixed("west_side", "west", [1], [[8.0], [8.0]]),
        ),
        [1],
        [[9.0], [9.0]],
        ["stream"],
        id="stream over a side",
    ),
    pytest.param(
        (_fixed("stream", "top", [2], [[9.0], [9.0]]), _fixed("ocean", "top", [2], [[0.5], [0.5]])),
        [2],
        [[0.5], [0.5]],
        ["ocean"],
        id="sea over a stream",
    ),
    pytest.param(
        (
            _fixed("west_side", "west", [0], [[8.0], [8.0]]),
            _fixed("south_side", "south", [0], [[6.0], [6.0]]),
        ),
        [0],
        [[6.0], [6.0]],
        ["south_side"],
        id="a corner goes to the later side of SIDE_ORDER",
    ),
    pytest.param(
        (
            _fixed("ocean", "top", [1, 2], [[5.0, 6.0], [5.0, 6.0]]),
            _fixed("west_side", "west", [2], [[9.0], [9.0]]),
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


_RANK = {"west_side": 0, "east_side": 1, "north_side": 2, "south_side": 3, "stream": 4, "ocean": 5}
"""The claim order of the merge, restated here as the law the property checks."""


@settings(max_examples=50, deadline=None)
@given(
    order=st.sampled_from([tuple(p) for p in itertools.permutations(range(4))]),
    cell_of=st.lists(st.integers(0, 3), min_size=4, max_size=4),
    head_of=st.lists(st.floats(min_value=-5.0, max_value=30.0), min_size=4, max_size=4),
)
def test_the_merged_head_is_the_most_physical_claimant_whatever_the_order(order, cell_of, head_of):
    candidates = ("ocean", "stream", "west_side", "south_side")
    boundaries = [
        _fixed(
            name,
            "top" if name in ("ocean", "stream") else "west",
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


def _drain(series, rule=DrainRule(), dem=None, ocean=None, stream=None, drop=None, sink=None):
    z = np.zeros(6, bool)
    return drain_rows(
        with_sides(quads()),
        column(),
        k(),
        np.asarray(series, dtype=float),
        rule,
        z if dem is None else dem,
        z if ocean is None else ocean,
        z if stream is None else stream,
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
    got = _drain([2.9e-3], rule=DrainRule(band_depth=2.0))
    # the band sits in the middle of its 2 m depth and its conductance is C * b / band,
    # a set value as well as a derived one: 0.0029 * 1 / 2 here
    assert got.elevation.tolist() == [9.0, 10.0, 11.0, 12.0, 8.0, 14.0]
    assert got.conductance.tolist() == [0.00145] * 6


def test_drain_rows_drop_mask_and_sink_zero():
    drop = np.zeros(6, bool)
    drop[[1, 3]] = True
    sink = np.zeros(6, bool)
    sink[2] = True
    got = _drain([0.0], rule=DrainRule(sink_fill=True), drop=drop, sink=sink)
    assert got.cells.tolist() == [0, 2, 4, 5]
    assert got.conductance.tolist() == [0.002, 0.0, 0.004, 0.002]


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
        got = drain_rows(
            grid,
            col,
            np.array([k]),
            np.array([0.0]),
            DrainRule(bed_thickness=2.0),
            z,
            z,
            z,
            z,
            None,
        )
        return float(got.conductance[0])

    base = conductance(k_value, area)
    assert base > 0.0
    assert conductance(3.0 * k_value, area) == pytest.approx(3.0 * base, rel=1e-12)
    assert conductance(k_value, 2.0 * area) == pytest.approx(2.0 * base, rel=1e-12)


def test_drain_sink_fill_without_a_mask_is_refused():
    with pytest.raises(ConfigError) as raised:
        _drain([0.0], rule=DrainRule(sink_fill=True))
    assert raised.value.code == "E101"


# -- the heads-above-bottom refusal -----------------------------------------------------------------


def test_heads_below_the_bottom_are_refused():
    grid = with_sides(quads())
    heads = (
        FixedHead("west_side", "west", np.array([0, 1]), np.array([0, 3]), np.array([[1.0, 2.0]])),
    )
    with pytest.raises(SolverError) as raised:
        check_heads_above_bottom(grid, column(), heads)
    assert raised.value.code == "E405"


def test_heads_above_the_bottom_pass():
    grid = with_sides(quads())
    heads = (FixedHead("ocean", "top", np.array([0]), np.array([0]), np.array([[50.0]])),)
    check_heads_above_bottom(grid, column(), heads)


# -- build_boundaries on the small grid -------------------------------------------------------------


def test_build_boundaries_sides_and_drainage():
    grid = with_sides(quads(), rivers=(1, 4))
    bcs = {
        "west_side": BoundaryOptions.model_validate(
            {"enabled": True, "id": "west_side", "value": 8.0}
        ),
        "stream": BoundaryOptions.model_validate({"enabled": True, "id": "stream", "value": 9.0}),
        "drainage": BoundaryOptions.model_validate({"enabled": True, "id": "drainage"}),
    }
    out = build_boundaries(bcs, grid, TOP, k(), column=column())
    assert [type(b).__name__ for b in out] == ["FixedHead", "FixedHead", "Drain"]
    stream, west, drain = out
    assert stream.where == "top"
    # cell 4 is pass-through on its top layer, so only layer 1 carries it
    assert stream.layers.tolist() == [0, 1, 1]
    assert stream.cells.tolist() == [1, 1, 4]
    assert stream.head.tolist() == [[9.0] * 3]
    assert west.where == "west"
    assert west.layers.tolist() == [0, 0, 1, 1]
    assert west.cells.tolist() == [0, 3, 0, 3]
    assert west.head.tolist() == [[8.0] * 4]
    assert drain.cells.tolist() == [0, 2, 3, 5]  # the river cells 1 and 4 are not drained
    assert drain.elevation.tolist() == [10.0, 12.0, 13.0, 15.0]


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
    bcs = {"ocean": BoundaryOptions.model_validate({"enabled": True, "id": "ocean", "value": 3.0})}
    out = build_boundaries(bcs, grid, ground, k(), column=col, dem_mask=dem_mask)
    (sea,) = out
    assert sea.where == "top"
    assert sea.cells.tolist() == [1, 2, 1, 2]  # cell 0 is masked, cells 3+ are above the sea level


def test_a_disabled_boundary_builds_nothing():
    grid = with_sides(quads())
    bcs = {"ocean": BoundaryOptions.model_validate({"enabled": False, "id": "ocean", "value": 0.0})}
    assert build_boundaries(bcs, grid, TOP, k(), column=column()) == ()


def test_a_scalar_side_value_is_static_a_list_value_is_not():
    grid = with_sides(quads())
    scalar = {
        "west_side": BoundaryOptions.model_validate(
            {"enabled": True, "id": "west_side", "value": 8.0}
        )
    }
    (west,) = [
        b
        for b in build_boundaries(scalar, grid, TOP, k(), column=column())
        if isinstance(b, FixedHead)
    ]
    assert west.static is True  # a scalar value with no forcing
    listed = {
        "west_side": BoundaryOptions.model_validate(
            {"enabled": True, "id": "west_side", "value": [8.0]}
        )
    }
    (west,) = [
        b
        for b in build_boundaries(listed, grid, TOP, k(), column=column())
        if isinstance(b, FixedHead)
    ]
    assert west.static is False  # a list, even a constant one, is not a scalar value
    ocean = {
        "ocean": BoundaryOptions.model_validate({"enabled": True, "id": "ocean", "value": 3.0})
    }
    (sea,) = build_boundaries(ocean, grid, TOP, k(), column=column())
    assert sea.static is False  # only a side carries the flag


# -- the registry: one line per new kind ------------------------------------------------------------


def test_a_new_row_of_boundaries_is_accepted(monkeypatch):
    import hydromodpy.model.boundaries as mod

    monkeypatch.setattr(
        mod, "BOUNDARIES", {**BOUNDARIES, "ghb_side": ("ghb", "west side", "diffusivity")}
    )
    got = BoundaryOptions.model_validate(
        {
            "enabled": True,
            "id": "ghb_side",
            "kind": "ghb",
            "value": 1e-3,
            "application_domain": "west side",
        }
    )
    assert got.kind == "ghb" and got.application_domain == "west side"
    with pytest.raises(ValueError, match="not interchangeable"):
        BoundaryOptions.model_validate(
            {"enabled": True, "id": "ghb_side", "kind": "dirichlet", "value": 1.0}
        )


# -- the traits --------------------------------------------------------------------------------------


def test_boundary_traits_read_the_bc_section():
    bcs = {"ocean": BoundaryOptions.model_validate({"enabled": True, "id": "ocean", "value": 0.0})}
    assert TRAITS["ocean"][1](bcs) is True
    assert TRAITS["west_side"][1](bcs) is False
    assert TRAITS["ocean"][0] == "flow.bc"


def test_drain_traits_read_the_solver_section():
    from hydromodpy.config.schema import solver_section

    def solver(**keys):
        return solver_section().model_validate(keys)

    assert TRAITS["sink_fill"][1](solver()) is False
    assert TRAITS["sink_fill"][1](solver(sink_fill=True)) is True
    assert TRAITS["drain_band_depth_m"][1](solver(drain_band_depth_m=2.0)) is True
    assert TRAITS["drain_bed_thickness_m"][1](solver(drain_bed_thickness_m=0.5)) is True
    assert TRAITS["drain_conductance_floor_m2_s"][1](solver(drain_conductance_floor_m2_s=1e-10))
    assert TRAITS["drain_band_depth_m"][0] == "solver"
