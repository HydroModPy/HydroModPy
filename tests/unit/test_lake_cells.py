"""Lake cells, wall drops and the lake mask: kernels in tables, then the oracle cases.

The small grid is 2 rows by 3 columns of 10 m by 20 m cells, row 0 at the north, as in
test_cells.py. Expected values of the kernel rows were computed once with the v2
functions (solver/modflow6/builders/_lake_geometry.py, lake_cells.py) on the same grid.
The oracle rows feed the target functions the v2 grid (`oracle_case.grid_of`), the v2
column before the carve (the aDump dump of the run) and the lake polygon of the raw run,
and compare to the v2 dump (`lake_cells|<id>`, `idomain`, `carved|botm`) and to the oracle
`inputs.npz` (`mf6/gwf6/disv/idomain`, `botm`). The wall line and the cut footprint of
lake_island are the ones the v2 `snap_wall_to_shore` produced on the case inputs.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
from shapely.geometry import LineString, Polygon, box

from hydromodpy.grid import Grid, polygon_rings
from hydromodpy.model.column import Column
from hydromodpy.model.lake_bed import carve_lake_bed
from hydromodpy.model.lake_cells import (
    apply_lake_mask,
    covered_cells,
    downstream_of_wall,
    lake_cells_of_lakes,
    polygon_overlap,
)
from hydromodpy.model.lakes import LakeOptions

ORACLE = Path(
    "/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21/oracle/cases"
)
V2 = Path(
    "/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21/work/L03/shared/v2"
)
RAW_ISLAND = Path("/home/bb/.cache/hmp-cible-oracle/runs/projects/lake_island/projects/case")
RAW_E2E = Path(
    "/home/bb/.cache/hmp-cible-oracle/runs/projects/lake_e2e/basetemp/"
    "test_lake_project_e2e_builds_l0/lake_run"
)
REF = Path("/home/bb/.cache/hmp-frozen/74654eb1d")
CRS = "EPSG:2154"

# The lake_island footprint after the v2 cutoff-wall cut, and the snapped wall line
# (v2 snap_wall_to_shore on inputs/lake_polygon.geojson + inputs/cutoff_wall.csv).
ISLAND_CUT = Polygon([(360, 300), (360, 260), (260, 260), (260, 300)])
ISLAND_WALL = LineString([(420.0, 300.0), (360.0, 300.0), (260.0, 300.0), (250.0, 300.0)])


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


def column_of(grid: Grid, nlay: int = 2) -> Column:
    n = grid.n_cells
    return Column(
        ground=np.full(n, 5.0),
        top=np.full(n, 5.0),
        botm=np.stack([np.full(n, -5.0), np.full(n, -10.0)])[:nlay],
        idomain=np.ones((nlay, n), dtype=np.int32),
    )


# (polygon, expected cells, expected overlap areas in m2), v2 polygon_overlap on the quads grid.
OVERLAP = [
    (box(5.0, 15.0, 45.0, 55.0), [0, 1, 2, 3, 4, 5], [100.0, 200.0, 200.0, 25.0, 50.0, 50.0]),
    (box(15.0, 25.0, 35.0, 45.0), [1, 2], [75.0, 150.0]),
]


@pytest.mark.parametrize(("polygon", "cells", "areas"), OVERLAP)
def test_polygon_overlap(polygon, cells, areas):
    got_cells, got_areas = polygon_overlap(quads(), polygon)
    assert got_cells.tolist() == cells
    assert np.array_equal(got_areas, np.asarray(areas, dtype=float))


def test_covered_cells():
    assert covered_cells(quads(), box(5.0, 15.0, 45.0, 55.0)).tolist() == [1, 2]


def test_shared_cells_go_to_the_largest_overlap():
    # v2 _resolve_shared_lake_cells on the same two polygons.
    cells, areas = lake_cells_of_lakes(
        quads(),
        column_of(quads()),
        {"lacA": box(0.0, 0.0, 25.0, 40.0), "lacB": box(15.0, 20.0, 35.0, 60.0)},
    )
    assert cells["lacA"] == [0, 1, 3, 4, 5]
    assert cells["lacB"] == [2]
    assert areas["lacB"][2] == 200.0


def test_enclosed_cell_is_absorbed():
    # A donut footprint: the ring cells overlap, the centre cell is enclosed by them
    # (v2 _fill_lake_enclosed_cells absorbs it with its full area).
    grid = quads(3, 3, 10.0, 10.0)
    donut = Polygon(box(0, 0, 30, 30).exterior.coords, [box(10, 10, 20, 20).exterior.coords])
    cells, areas = lake_cells_of_lakes(grid, column_of(grid), {"lac": donut})
    assert cells["lac"] == [0, 1, 2, 3, 5, 6, 7, 8, 4]
    assert areas["lac"][4] == 100.0


def test_wall_drops_the_downstream_cells():
    grid = quads(3, 3, 10.0, 10.0)
    line = LineString([(30.0, 20.0), (0.0, 20.0)])
    cells, areas = lake_cells_of_lakes(
        grid, column_of(grid), {"lac": box(0, 0, 30, 30)}, wall_lines={"lac": line}
    )
    assert cells["lac"] == [3, 4, 5, 6, 7, 8]
    assert set(areas["lac"]) == {3, 4, 5, 6, 7, 8}


def test_downstream_of_wall():
    line = LineString([(60.0, 20.0), (0.0, 20.0)])
    points = np.array([[30.0, 30.0], [30.0, 10.0], [30.0, 20.0]])
    assert downstream_of_wall(line, points).tolist() == [True, False, False]


def test_apply_lake_mask():
    grid = quads()
    masked = apply_lake_mask(column_of(grid), {"lac": [1, 4]}, occupied_layers=1)
    assert masked.idomain.tolist() == [[1, 0, 1, 1, 0, 1], [1, 1, 1, 1, 1, 1]]
    assert masked.idomain.dtype == np.int32


# -- oracle cases ---------------------------------------------------------------------------


def _dump_column(name: str) -> tuple[Column, np.lib.npyio.NpzFile]:
    dump = np.load(V2 / f"{name}.npz", allow_pickle=True)
    column = Column(
        ground=dump["ground"],
        top=dump["top_raw"],
        botm=dump["botm_raw"],
        idomain=dump["idomain_raw"].astype(np.int32),
    )
    return column, dump


def _sys_path_shared():
    import sys

    sys.path.insert(
        0,
        "/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21/work/L03/shared",
    )


@pytest.mark.skipif(
    not (ORACLE / "projects/lake_island/a6_lake_and_wall/inputs.npz").exists()
    or not (V2 / "lake_island__a6_lake_and_wall.npz").exists()
    or not (RAW_ISLAND / "inputs/lake_polygon.geojson").exists(),
    reason="oracle snapshot, v2 dump or raw lake_island inputs missing",
)
def test_lake_island_a6_lake_and_wall_against_the_oracle():
    _sys_path_shared()
    import geopandas as gpd
    from oracle_case import grid_of, inputs, snapshot

    snap = snapshot("projects/lake_island/a6_lake_and_wall")
    grid = grid_of(snap)
    arr = inputs(snap)
    column, dump = _dump_column("lake_island__a6_lake_and_wall")
    shore = polygon_rings(gpd.read_file(RAW_ISLAND / "inputs/lake_polygon.geojson").union_all())
    cells, areas = lake_cells_of_lakes(
        grid,
        column,
        {"reservoir": ISLAND_CUT},
        wall_lines={"reservoir": ISLAND_WALL},
        shore_lines=shore,
    )
    assert np.array_equal(np.asarray(cells["reservoir"]), dump["lake_cells|reservoir"])
    keys = dump["lake_area_by_cell|reservoir|keys"]
    got = np.asarray([areas["reservoir"][int(k)] for k in keys])
    assert np.array_equal(got, dump["lake_area_by_cell|reservoir|values"])
    masked = apply_lake_mask(
        column,
        cells,
        occupied_layers_by_lake={"reservoir": int(dump["lake_occupied_layers|reservoir"])},
    )
    assert np.array_equal(masked.idomain, arr["mf6/gwf6/disv/idomain"])
    assert np.array_equal(masked.idomain, dump["idomain"].astype(np.int32))
    assert np.array_equal(masked.botm, arr["mf6/gwf6/disv/botm"])


@pytest.mark.skipif(
    not (ORACLE / "projects/lake_e2e/lake_e2e/inputs.npz").exists()
    or not (V2 / "lake_e2e__lake_e2e.npz").exists()
    or not (RAW_E2E / "data/lake_geometry/lac0.gpkg").exists(),
    reason="oracle snapshot, v2 dump or raw lake_e2e inputs missing",
)
def test_lake_e2e_against_the_oracle():
    _sys_path_shared()
    import geopandas as gpd
    from oracle_case import grid_of, inputs, snapshot

    snap = snapshot("projects/lake_e2e/lake_e2e")
    grid = grid_of(snap)
    arr = inputs(snap)
    column, dump = _dump_column("lake_e2e__lake_e2e")
    poly = gpd.read_file(RAW_E2E / "data/lake_geometry/lac0.gpkg").union_all()
    cells, areas = lake_cells_of_lakes(grid, column, {"lac0": poly})
    assert np.array_equal(np.asarray(cells["lac0"]), dump["lake_cells|lac0"])
    keys = dump["lake_area_by_cell|lac0|keys"]
    got = np.asarray([areas["lac0"][int(k)] for k in keys])
    assert np.array_equal(got, dump["lake_area_by_cell|lac0|values"])
    masked = apply_lake_mask(column, cells, occupied_layers_by_lake={"lac0": 1})
    assert np.array_equal(masked.idomain, arr["mf6/gwf6/disv/idomain"])
    assert np.array_equal(masked.botm, arr["mf6/gwf6/disv/botm"])


@pytest.mark.skipif(
    not (ORACLE / "projects/cheze_valley/cheze_valley/inputs.npz").exists()
    or not (V2 / "cheze_valley__cheze_valley.npz").exists()
    or not (REF / "tests/data/sfr_cheze/lake_geometry.gpkg").exists(),
    reason="oracle snapshot, v2 dump or the cheze lake geometry missing",
)
def test_cheze_valley_against_the_oracle():
    _sys_path_shared()
    import geopandas as gpd
    from oracle_case import grid_of, inputs, snapshot

    snap = snapshot("projects/cheze_valley/cheze_valley")
    grid = grid_of(snap)
    arr = inputs(snap)
    column, dump = _dump_column("cheze_valley__cheze_valley")
    poly = gpd.read_file(REF / "tests/data/sfr_cheze/lake_geometry.gpkg").union_all()
    cells, areas = lake_cells_of_lakes(grid, column, {"res0": poly})
    assert np.array_equal(np.asarray(cells["res0"]), dump["lake_cells|res0"])
    masked = apply_lake_mask(column, cells, occupied_layers_by_lake={"res0": 1})
    assert np.array_equal(masked.idomain, arr["mf6/gwf6/disv/idomain"])
    assert np.array_equal(masked.botm, arr["mf6/gwf6/disv/botm"])


@pytest.mark.skipif(
    not (V2 / "lake_island__carve_fixed.npz").exists()
    or not (RAW_ISLAND / "inputs/lake_bathymetry.tif").exists()
    or not (RAW_ISLAND / "inputs/lake_abacus.csv").exists(),
    reason="v2 carve dump or raw lake_island bathymetry/abacus missing",
)
@pytest.mark.parametrize(
    ("tag", "dynamic", "mask"), [("carve_fixed", False, True), ("carve_marnage", True, False)]
)
def test_the_bed_carve_against_the_v2_dump(tag, dynamic, mask):
    _sys_path_shared()
    import geopandas as gpd
    import pandas as pd
    import rasterio
    from oracle_case import grid_of, snapshot

    from hydromodpy.terrain.dem import Raster

    grid = grid_of(snapshot("projects/lake_island/a6_lake_and_wall"))
    column, dump = _dump_column(f"lake_island__{tag}")
    shore = polygon_rings(gpd.read_file(RAW_ISLAND / "inputs/lake_polygon.geojson").union_all())
    cells, areas = lake_cells_of_lakes(
        grid,
        column,
        {"reservoir": ISLAND_CUT},
        wall_lines={"reservoir": ISLAND_WALL},
        shore_lines=shore,
    )
    with rasterio.open(RAW_ISLAND / "inputs/lake_bathymetry.tif") as src:
        raster = Raster(
            np.asarray(src.read(1), dtype=float),
            tuple(src.transform)[:6],
            src.crs.to_string() if src.crs else None,
            src.nodata,
        )
    table = pd.read_csv(RAW_ISLAND / "inputs/lake_abacus.csv", comment="#")
    abacus = {"reservoir": {c: [float(v) for v in table[c]] for c in ("stage", "volume", "sarea")}}
    options = LakeOptions.model_validate(
        {
            "enabled": True,
            "bedleak": 1e-6,
            "initial_stage": 10.0,
            "bed_reconstruction": {"enabled": True, "dynamic_area": dynamic},
        }
    )
    carved, beds = carve_lake_bed(
        column,
        grid,
        cells,
        areas,
        {"reservoir": options},
        bathymetry={"reservoir": raster},
        abacus=abacus,
    )
    assert np.array_equal(carved.botm, dump["carved|botm"])
    assert np.array_equal(carved.top, dump["carved|top"])
    bed = beds["reservoir"]
    keys = dump["lake_bed_reconstruction|reservoir|bed_by_cell|keys"]
    got = np.asarray([bed.bed_by_cell[int(k)] for k in keys])
    assert np.array_equal(got, dump["lake_bed_reconstruction|reservoir|bed_by_cell|values"])
    if mask:
        occ_keys = dump["lake_occupied_layers_by_cell|reservoir|keys"]
        got_occ = np.asarray([bed.occupied_by_cell[int(k)] for k in occ_keys])
        assert np.array_equal(got_occ, dump["lake_occupied_layers_by_cell|reservoir|values"])
        masked = apply_lake_mask(
            carved,
            cells,
            occupied_layers_by_lake={"reservoir": 1},
            occupied_layers_by_cell={"reservoir": bed.occupied_by_cell},
        )
        assert np.array_equal(masked.idomain, dump["idomain"].astype(np.int32))
        assert np.array_equal(masked.botm, dump["botm"])
    else:
        assert np.array_equal(carved.idomain, dump["idomain"].astype(np.int32))
