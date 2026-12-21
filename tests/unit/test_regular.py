"""The regular engine: shape, vertices, river chains, staircase faces, sides and refusals.

Expected numbers of the line-family rows come from the v2 regular engine run on the same
DEM grid (1000..2000 by 2000..2750, 25 m, 30 x 40) and the same four hand-drawn families.
The oracle rows compare the arrays of `mesh.npz` of the v2 runs, and skip when it is missing.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
from shapely.geometry import LineString as L
from shapely.geometry import box

from hydromodpy.errors import MeshError
from hydromodpy.mesh.options import MeshOptions
from hydromodpy.mesh.plan import LineFamily, MeshInputs, MeshPlan, RasterGrid, plan
from hydromodpy.mesh.regular import ENGINES, regular

ORACLE = Path(
    "/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21/oracle/cases/projects"
)
LAKE_FILE = Path("/home/bb/.cache/hmp-frozen/74654eb1d/tests/data/sfr_cheze/lake_geometry.gpkg")
CRS = "EPSG:2154"
GRID = RasterGrid(1000.0, 2000.0, 2000.0, 2750.0, 25.0, 25.0, 30, 40, CRS)
DOMAIN = box(1000.0, 2000.0, 2000.0, 2750.0)
FAMILIES = {
    "rivers": LineFamily(
        "rivers",
        "cell",
        (
            L([(1010, 2010), (1300, 2300), (1700, 2500)]),
            L([(1500, 2700), (1500, 2400), (1700, 2500)]),
        ),
    ),
    "geology": LineFamily(
        "geology",
        "face",
        (
            L([(1000, 2300), (1300, 2400), (1500, 2500), (2000, 2650)]),
            L([(1500, 2500), (1500, 2750)]),
        ),
        ("A", "B"),
        ("C", "D"),
    ),
    "lakes": LineFamily(
        "lakes",
        "face",
        (L([(1100, 2100), (1300, 2100), (1300, 2300), (1100, 2300), (1100, 2100)]),),
        ("lake",),
        ("land",),
        True,
    ),
    "barriers": LineFamily(
        "barriers", "face", (L([(1700, 2000), (1700, 2600)]), L([(1200, 2500), (1600, 2400)]))
    ),
}


def build(shape=None, names=(), **plan_args):
    lines = tuple(sorted((FAMILIES[n] for n in names), key=lambda f: f.name))
    options = MeshOptions(**({"regular": {"shape": shape}} if shape else {}))
    mesh_plan = MeshPlan(domain=DOMAIN, grid=GRID, nominal_size=25.0, lines=lines, **plan_args)
    return regular(options, mesh_plan)


def test_engine_name() -> None:
    assert ENGINES == {"regular": regular}


# (shape, family) -> (chains as (id, n cells, first, last, sum), face rows per family,
# sum of cell_a, sum of cell_b, zone histogram of cell_zone shifted by one, zone names)
ROWS = [
    (
        (30, 40),
        "rivers",
        [(0, 28, 1160, 427, 20298), (1, 31, 99, 427, 10996)],
        [30, 30, 40, 40],
        83930,
        -140,
        None,
        (),
    ),
    (
        (30, 40),
        "geology",
        [],
        [30, 30, 40, 40, 64],
        108272,
        25826,
        [0, 140, 286, 774],
        ("A", "B", "C", "D"),
    ),
    ((30, 40), "lakes", [], [30, 30, 40, 40, 32], 111690, 27620, [0, 64, 1136], ("lake", "land")),
    ((30, 40), "barriers", [], [30, 30, 40, 40, 44], 110570, 27160, None, ()),
    (
        (15, 20),
        "rivers",
        [(0, 14, 280, 113, 2511), (1, 15, 29, 113, 1310)],
        [15, 15, 20, 20],
        10465,
        -70,
        None,
        (),
    ),
    (
        (15, 20),
        "geology",
        [],
        [15, 15, 20, 20, 32],
        13379,
        3256,
        [0, 35, 71, 194],
        ("A", "B", "C", "D"),
    ),
    ((15, 20), "lakes", [], [15, 15, 20, 20, 16], 13881, 3346, [0, 16, 284], ("lake", "land")),
    ((15, 20), "barriers", [], [15, 15, 20, 20, 22], 13757, 3392, None, ()),
]


@pytest.mark.parametrize("shape,name,chains,counts,sum_a,sum_b,zones,zone_names", ROWS)
def test_line_families_like_the_v2(shape, name, chains, counts, sum_a, sum_b, zones, zone_names):
    grid = build(shape, (name,))
    assert [
        (c.chain_id, c.cells.size, c.cells[0], c.cells[-1], c.cells.sum()) for c in grid.chains
    ] == chains
    assert all(c.family == "rivers" and c.cells.dtype == np.int64 for c in grid.chains)
    assert np.bincount(grid.faces.family).tolist() == counts
    assert grid.faces.cell_a.sum() == sum_a
    assert grid.faces.cell_b.sum() == sum_b
    assert grid.zone_names == zone_names
    if zones is None:
        assert grid.cell_zone is None
    else:
        assert grid.cell_zone.dtype == np.int32
        assert np.bincount(grid.cell_zone + 1).tolist() == zones


def test_layout_and_notes() -> None:
    native = build(None)
    assert native.shape == (30, 40) and native.cells.dtype == np.int64
    assert native.center_kind == "cell_center" and native.engine == "regular"
    assert native.faces.names == (
        "boundary:west",
        "boundary:east",
        "boundary:south",
        "boundary:north",
    )
    assert len(native.notes) == 1 and native.notes[0].startswith("a side head")
    coarse = build((15, 20))
    assert coarse.notes[0] == "regular resamples the DEM to 15 x 20 cells of 50 x 50 m"
    assert coarse.vertices[0].tolist() == [1000.0, 2750.0]
    assert coarse.vertices[-1].tolist() == [2000.0, 2000.0]
    sized = build(None, size_field=object())
    assert sized.notes[0] == "regular ignores the size field"


def test_cell_size_gives_a_coarser_grid() -> None:
    mesh_plan = MeshPlan(domain=DOMAIN, grid=GRID, nominal_size=50.0)
    grid = regular(MeshOptions(cell_size=50.0), mesh_plan)
    assert grid.shape == (15, 20)


@pytest.mark.parametrize(
    "nominal,triangulation,message",
    [
        (10.0, None, "cannot mesh finer than the DEM"),
        (25.0, object(), "cannot use an input triangulation"),
    ],
    ids=["finer_than_dem", "triangulation"],
)
def test_refusals(nominal, triangulation, message) -> None:
    mesh_plan = MeshPlan(
        domain=DOMAIN, grid=GRID, nominal_size=nominal, triangulation=triangulation
    )
    with pytest.raises(MeshError, match=message) as info:
        regular(MeshOptions(), mesh_plan)
    assert info.value.code == "E303"
    assert str(info.value).startswith("HMPY.E303: ")


# Oracle: grid from the DEM axes of the v2 run, then every array of mesh.npz.
ORACLE_CASES = [
    ("example_00/aber_example_00", None),
    ("cheze_valley/cheze_valley", (30, 30)),
    ("regression_fast_mf6/example_12_launcher_fast", (60, 60)),
    ("demo_transient/demo_mf6", None),
    ("val_calibration_network/0001", (1, 400)),
]


def oracle_grid(case: str, shape):
    folder = ORACLE / case
    if not (folder / "mesh.npz").exists():
        pytest.skip(f"oracle snapshot {case} is missing")
    fields = np.load(folder / "fields.npz")
    x, y = fields["geographic|watershed_dem_x"], fields["geographic|watershed_dem_y"]
    dx = abs(x[1] - x[0]) if x.size > 1 else 2.0
    dy = abs(y[1] - y[0]) if y.size > 1 else dx
    raster = RasterGrid(
        x[0] - dx / 2, x[-1] + dx / 2, y[-1] - dy / 2, y[0] + dy / 2, dx, dy, y.size, x.size, CRS
    )
    return folder, raster


@pytest.mark.parametrize("case,shape", ORACLE_CASES)
def test_oracle_meshes(case, shape) -> None:
    folder, raster = oracle_grid(case, shape)
    domain = box(raster.xmin, raster.ymin, raster.xmax, raster.ymax)
    options = MeshOptions(**({"regular": {"shape": shape}} if shape else {}))
    inputs = MeshInputs(domain=domain, grid=raster)
    if case.startswith("cheze"):
        import geopandas as gpd

        if not LAKE_FILE.exists():
            pytest.skip("lake geometry of the v2 tests is missing")
        wall = L([(301000.0, 6700600.0), (301000.0, 6702000.0)])
        lake = gpd.read_file(LAKE_FILE).geometry.iloc[0]
        inputs = MeshInputs(
            domain=domain, grid=raster, lakes=(("res0", lake),), barriers=(("wall", wall),)
        )
    grid = regular(options, plan(options, inputs))
    stored = np.load(folder / "mesh.npz")
    table = grid.faces
    mine = {
        "vertices": grid.vertices,
        "connectivity": grid.cells,
        "centers": grid.centres,
        "chain_id": np.array([c.chain_id for c in grid.chains], dtype=np.int64),
        "chain_length": np.array([c.cells.size for c in grid.chains], dtype=np.int64),
        "chain_cells": np.concatenate([c.cells for c in grid.chains] or [np.empty(0, np.int64)]),
        **{
            f"faces/{k}": getattr(table, k)
            for k in ("family", "cell_a", "cell_b", "node_a", "node_b", "zone_left", "zone_right")
        },
    }
    assert set(stored.files) == set(mine)
    for key in stored.files:
        assert mine[key].dtype == stored[key].dtype, key
        assert np.array_equal(mine[key], stored[key]), key
