"""Boundary conditions: option rows, the cell and drain kernels, and the oracle snapshots of the v2.

Expected numbers of the kernels come from the v2 functions run once on the same arrays
(`boundary_period_series`, `hk_fallback_drain_conductance`, `drain_discharge_band`); the oracle
tests read the v2 snapshots and compare cell ids exactly, heads and rates after the 16-digit
cast of the package files, elevations and conductances to one ulp (the text round trip).
"""

from __future__ import annotations

import sys
import tomllib
from pathlib import Path

import numpy as np
import pytest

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
from hydromodpy.time import TimeOptions, axis_of

ORACLE = Path(
    "/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21/oracle/cases"
)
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


def r16(a) -> np.ndarray:
    a = np.asarray(a, dtype=float)
    return np.array([float(f"{x:.16g}") for x in a.reshape(-1)]).reshape(a.shape)


def close16(a, b) -> bool:
    """Equal after the 16-digit cast of the package files, else within one ulp."""
    a, b = r16(a), r16(b)
    return a.shape == b.shape and (
        np.array_equal(a, b) or bool(np.allclose(a, b, rtol=3e-16, atol=0.0))
    )


# -- period_series, the v2 boundary_period_series -------------------------------------------------

SERIES = [
    (5.0, 3, [5.0, 5.0, 5.0]),
    ([7.0], 3, [7.0, 7.0, 7.0]),
    ([1.0, 2.0, 3.0], 3, [1.0, 2.0, 3.0]),
    ([1.0, 2.0, 3.0, 4.0], 1, [1.0]),
]


@pytest.mark.parametrize(("value", "nper", "want"), SERIES)
def test_period_series(value, nper, want):
    assert np.array_equal(period_series(value, nper, "x"), np.asarray(want))


def test_period_series_refusals():
    with pytest.raises(ValueError, match="length \\(2\\) must be 1 or match nper \\(3\\)"):
        period_series([1.0, 2.0], 3, "x")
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


# -- the support cells, layers, ocean mask ----------------------------------------------------------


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


# -- the merge of the fixed heads -------------------------------------------------------------------


def test_merge_keeps_the_first_row_and_the_last_head():
    a = FixedHead("ocean", "top", np.array([0, 0]), np.array([1, 2]), np.array([[5.0, 6.0]]))
    b = FixedHead("west_side", "west", np.array([0]), np.array([2]), np.array([[9.0]]))
    layers, cells, head = merge_fixed_heads((a, b))
    assert layers.tolist() == [0, 0]
    assert cells.tolist() == [1, 2]
    assert head.tolist() == [[5.0, 9.0]]


# -- the drain rows (v2 numbers) --------------------------------------------------------------------


def test_drain_rows_derive_the_conductance_from_k():
    grid = with_sides(quads())
    col = column()
    got = drain_rows(
        grid,
        col,
        k(),
        np.array([0.0]),
        DrainRule(),
        np.zeros(6, bool),
        np.zeros(6, bool),
        np.zeros(6, bool),
        np.zeros(6, bool),
        None,
    )
    assert got.layers.tolist() == [0, 0, 0, 0, 1, 0]
    assert np.array_equal(got.cells, np.arange(6))
    assert got.elevation.tolist() == [10.0, 11.0, 12.0, 13.0, 9.0, 15.0]
    assert got.conductance.tolist() == [0.002, 0.002, 0.002, 0.002, 0.004, 0.002]
    assert got.periods is None


def test_drain_rows_configured_value_floor_and_band():
    grid = with_sides(quads())
    col = column()
    got = drain_rows(
        grid,
        col,
        k(),
        np.array([2.9e-3]),
        DrainRule(band_depth=2.0),
        np.zeros(6, bool),
        np.zeros(6, bool),
        np.zeros(6, bool),
        np.zeros(6, bool),
        None,
    )
    assert got.elevation.tolist() == [9.0, 10.0, 11.0, 12.0, 8.0, 14.0]
    assert got.conductance.tolist() == [0.00145] * 6


def test_drain_rows_drop_mask_and_sink_zero():
    grid = with_sides(quads())
    col = column()
    drop = np.zeros(6, bool)
    drop[[1, 3]] = True
    sink = np.zeros(6, bool)
    sink[2] = True
    got = drain_rows(
        grid,
        col,
        k(),
        np.array([0.0]),
        DrainRule(sink_fill=True),
        np.zeros(6, bool),
        np.zeros(6, bool),
        np.zeros(6, bool),
        drop,
        sink,
    )
    assert got.cells.tolist() == [0, 2, 4, 5]
    assert got.conductance.tolist() == [0.002, 0.0, 0.004, 0.002]


def test_drain_rows_emit_a_period_only_when_the_value_changes():
    grid = with_sides(quads())
    got = drain_rows(
        grid,
        column(),
        k(),
        np.array([0.0, 0.0, 2.9e-3, 2.9e-3]),
        DrainRule(),
        np.zeros(6, bool),
        np.zeros(6, bool),
        np.zeros(6, bool),
        np.zeros(6, bool),
        None,
    )
    assert got.periods.tolist() == [0, 2]
    assert got.conductance.shape == (2, 6)
    assert got.conductance[1].tolist() == [0.0029] * 6


def test_drain_sink_fill_without_a_mask_is_refused():
    with pytest.raises(ConfigError) as raised:
        drain_rows(
            with_sides(quads()),
            column(),
            k(),
            np.array([0.0]),
            DrainRule(sink_fill=True),
            np.zeros(6, bool),
            np.zeros(6, bool),
            np.zeros(6, bool),
            np.zeros(6, bool),
            None,
        )
    assert raised.value.code == "E101"
    assert str(raised.value).startswith(
        "HMPY.E101: solver.sink_fill is on but no closed-depression mask"
    )


# -- the heads-above-bottom refusal -----------------------------------------------------------------


def test_heads_below_the_bottom_are_refused():
    grid = with_sides(quads())
    heads = (
        FixedHead("west_side", "west", np.array([0, 1]), np.array([0, 3]), np.array([[1.0, 2.0]])),
    )
    with pytest.raises(SolverError) as raised:
        check_heads_above_bottom(grid, column(), heads)
    assert raised.value.code == "E405"
    assert str(raised.value).startswith(
        "HMPY.E405: A constant head is below the bottom of its cell"
    )
    assert "flow.bc.west_side: 2 cell(s)" in str(raised.value)
    assert "layer 0 row 0 column 0 (head 1.00 m, bottom 5.00 m, period 1)" in str(raised.value)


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
    assert west.static is True  # a scalar value with no forcing, the v2 static side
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


# -- the registry: one line per new kind (MO26) ------------------------------------------------------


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


# -- the oracle snapshots of the v2 ------------------------------------------------------------------


def _grid_of(snap: Path) -> Grid:
    import pandas as pd

    from hydromodpy.grid import FaceTable

    m = np.load(snap / "mesh.npz")
    faces = None
    if "faces/family" in m.files:
        t = pd.read_parquet(snap / "tables" / "mesh_face_families.parquet").sort_values("face_row")
        names = tuple(dict.fromkeys(t["family"].tolist()))
        codes = m["faces/family"]
        by_code = {}
        for code, fam in zip(codes.tolist(), t["family"].tolist()):
            by_code.setdefault(int(code), fam)
        names = tuple(by_code.get(i, f"family{i}") for i in range(int(codes.max()) + 1))
        faces = FaceTable(
            names,
            m["faces/family"],
            m["faces/cell_a"],
            m["faces/cell_b"],
            m["faces/node_a"],
            m["faces/node_b"],
            m["faces/zone_left"],
            m["faces/zone_right"],
        )
    chains = []
    if "chain_id" in m.files:
        start = 0
        for cid, n in zip(m["chain_id"].tolist(), m["chain_length"].tolist()):
            chains.append(Chain("rivers", int(cid), m["chain_cells"][start : start + n]))
            start += n
    return Grid(
        vertices=m["vertices"],
        cells=m["connectivity"],
        centres=m["centers"],
        engine="regular",
        faces=faces,
        chains=tuple(chains),
    )


def _case(snap: Path):
    z = {k.replace("|", "/"): v for k, v in np.load(snap / "inputs.npz").items()}
    cfg = tomllib.loads((snap / "config.toml").read_text())
    grid = _grid_of(snap)
    idomain = z["mf6/gwf6/disv/idomain"].astype(np.int32)
    ground = z["hmp/ground/ground"]
    col = Column(ground=ground, top=ground, botm=z["mf6/gwf6/disv/botm"], idomain=idomain)
    nper = int(z["mf6/sim/tdis/perioddata/perlen"].size)
    tcfg = cfg.get("simulation", {}).get("time")
    time = (
        axis_of(
            TimeOptions.model_validate(tcfg),
            steady=cfg.get("flow", {}).get("flow_regime", "steady") == "steady",
        )
        if tcfg
        else None
    )
    bc = {
        key: BoundaryOptions.model_validate({**value, "id": key})
        for key, value in cfg.get("flow", {}).get("bc", {}).items()
    }
    solver = cfg.get("solver", {})
    rule = DrainRule(
        solver.get("drain_bed_thickness_m", 1.0),
        solver.get("drain_conductance_floor_m2_s", 1e-12),
        solver.get("drain_band_depth_m", 0.0),
        solver.get("sink_fill", False),
    )
    dem_mask = top_active_layer(idomain) < 0
    if "mf6/gwf6/lak/connectiondata/cellid" in z:
        dem_mask = dem_mask | ((idomain[0] <= 0) & (idomain.max(axis=0) > 0))
    return (
        z,
        cfg,
        grid,
        col,
        ground,
        z["hmp/flow_properties/hydraulic_conductivity"],
        bc,
        rule,
        nper,
        time,
        dem_mask,
    )


def _close(a, b) -> bool:
    return close16(a, b)


def test_oracle_lake_island_chd_and_drn():
    snap = ORACLE / "projects/lake_island/a6_lake_and_wall"
    if not (snap / "inputs.npz").exists():
        pytest.skip("oracle snapshot of lake_island is missing")
    z, cfg, grid, col, ground, hk, bc, rule, nper, time, dem_mask = _case(snap)
    out = build_boundaries(bc, grid, ground, hk, rule, column=col, time=time, dem_mask=dem_mask)
    heads = tuple(b for b in out if isinstance(b, FixedHead))
    layers, cells, head = merge_fixed_heads(heads)
    want = z["mf6/gwf6/chd_0/stress_period_data/0/cellid"]
    assert np.array_equal(want, np.column_stack([layers, cells]).astype(float))
    assert _close(z["mf6/gwf6/chd_0/stress_period_data/0/head"], head[0])
    drain = next(b for b in out if isinstance(b, Drain))
    want = z["mf6/gwf6/drn/stress_period_data/0/cellid"]
    assert np.array_equal(want, np.column_stack([drain.layers, drain.cells]).astype(float))
    assert _close(z["mf6/gwf6/drn/stress_period_data/0/elev"], drain.elevation)
    assert _close(z["mf6/gwf6/drn/stress_period_data/0/cond"], drain.conductance)


@pytest.mark.parametrize(
    "snap",
    [
        ORACLE / "projects/example_04/nancon_intermittence_mf6",
        ORACLE / "projects/demo_transient/demo_mf6",
        ORACLE / "validation/dupuit_seepage_limit_1d__modflow6",
        ORACLE / "projects/regression_fast_mf6/example_12_launcher_fast",
    ],
)
def test_oracle_drn_rows(snap):
    if not (snap / "inputs.npz").exists():
        pytest.skip("oracle snapshot is missing")
    z, cfg, grid, col, ground, hk, bc, rule, nper, time, dem_mask = _case(snap)
    out = build_boundaries(bc, grid, ground, hk, rule, column=col, time=time, dem_mask=dem_mask)
    drain = next(b for b in out if isinstance(b, Drain))
    want = z["mf6/gwf6/drn/stress_period_data/0/cellid"]
    assert np.array_equal(want, np.column_stack([drain.layers, drain.cells]).astype(float))
    assert _close(z["mf6/gwf6/drn/stress_period_data/0/elev"], drain.elevation)
    assert _close(z["mf6/gwf6/drn/stress_period_data/0/cond"], drain.conductance)


@pytest.mark.parametrize(
    "snap",
    [
        ORACLE / "validation/dupuit_fixed_head_1d__modflow6",
        ORACLE / "validation/dupuit_divide_river_1d__modflow6",
        ORACLE / "validation/dupuit_circular_island_ocean_2d__modflow6",
        ORACLE / "projects/lake_island/a6_lake_and_wall",
    ],
)
def test_oracle_chd_rows(snap):
    if not (snap / "inputs.npz").exists():
        pytest.skip("oracle snapshot is missing")
    z, cfg, grid, col, ground, hk, bc, rule, nper, time, dem_mask = _case(snap)
    out = build_boundaries(bc, grid, ground, hk, rule, column=col, time=time, dem_mask=dem_mask)
    heads = tuple(b for b in out if isinstance(b, FixedHead))
    layers, cells, head = merge_fixed_heads(heads)
    key = "mf6/gwf6/chd_0/stress_period_data/0"
    if key + "/cellid" not in z:
        pytest.skip("no fixed head in this run")
    assert np.array_equal(z[key + "/cellid"], np.column_stack([layers, cells]).astype(float))
    assert _close(z[key + "/head"], head[0])


def test_oracle_ocean_ring_of_the_circular_island():
    snap = ORACLE / "validation/dupuit_circular_island_ocean_2d__modflow6"
    if not (snap / "inputs.npz").exists():
        pytest.skip("oracle snapshot is missing")
    z, cfg, grid, col, ground, hk, bc, rule, nper, time, dem_mask = _case(snap)
    out = build_boundaries(bc, grid, ground, hk, rule, column=col, time=time, dem_mask=dem_mask)
    (sea,) = [b for b in out if isinstance(b, FixedHead)]
    want = z["mf6/gwf6/chd_0/stress_period_data/0/cellid"]
    got = np.column_stack([sea.layers, sea.cells]).astype(float)
    assert np.array_equal(want, got)
    # the ring is the cells at or under the sea level, every layer of them
    ring = np.unique(got[:, 1]).astype(int)
    assert np.array_equal(np.flatnonzero((ground <= 0.0) & ~dem_mask), ring)
