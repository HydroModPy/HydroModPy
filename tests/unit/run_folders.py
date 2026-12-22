"""A small sealed run folder made by hand, shared by the tests of `runs/`.

    from tests.unit.run_folders import make_run
    run = make_run(scratch)

The run is 5 x 4 cells of 10 m (20 cells), 3 layers, 12 monthly periods of 2002, with a
hole of inactive cells (16 to 19) and one lake station. Its fields are written with
`precision="exact"`, so the values a test reads back are the ones written, and every
reduction of them is computed by hand in the test that uses it:

- `cell_area` is 100 m2 everywhere; `catchment_fraction` is 1 on cells 0-9, 0.5 on
  10-14, 0 on 15-19; `cell_activity` is 0 on cells 16-19 of every layer, and the fields
  are NaN there.
- `head[t, l, f] = 100 + 10 * l + f`, `water_table_altitude[t, f] = 50 + t`,
  `budget_recharge[t, l, f] = (f + 1) * 2**-20` m3/s (extensive, exact in float32).
- `discharge` at station NANCON is 2.0 m3/s at every period; `stage` at LAKE1 is
  20 + t m.
- the layers `catchment` (30 x 20 m box) and `stream_network` (one line), the terrain
  raster `watershed_dem` (3 x 4 pixels of 10 m, 1 to 11 and one no-data pixel), and two
  records of the gauge NANCON, in January and March.
- `solutes=("nitrate", "chloride")` adds one concentration per solute, 1 and 2 kg/m3.
- `zones.gpkg` beside the project holds two polygons: "upper" covers y >= 25 m (cells of
  rows 0-1 fully, row 2 by half) and "lower" covers y <= 25 m.
"""

from __future__ import annotations

import os
from pathlib import Path

import numpy as np
import pandas as pd

from hydromodpy.grid import Grid
from hydromodpy.io import atomic_write_text
from hydromodpy.runs import folder, identity
from hydromodpy.runs.run import Run, open
from hydromodpy.runs.zarr_store import FolderStore, write_layer

ROWS, COLS, CELL_M = 5, 4, 10.0
N_CELLS = ROWS * COLS
N_LAYERS = 3
YEAR = 2002

CONFIG = """\
[run]
name = "demo"
start = 2002-01-01
end = 2002-12-31
step = "1 month"
regime = "transient"

[study]
title = "A hand-made run for the tests of runs/"
"""


def grid_of() -> Grid:
    """The 5 x 4 mesh of 10 m cells, row 0 at the north, anticlockwise quads."""
    vertices = np.asarray(
        [(c * CELL_M, r * CELL_M) for r in range(ROWS + 1) for c in range(COLS + 1)],
        dtype=float,
    )

    def node(r: int, c: int) -> int:
        return r * (COLS + 1) + c

    cells = np.asarray(
        [
            [
                node(ROWS - 1 - i, j),
                node(ROWS - 1 - i, j + 1),
                node(ROWS - i, j + 1),
                node(ROWS - i, j),
            ]
            for i in range(ROWS)
            for j in range(COLS)
        ],
        dtype=np.int64,
    )
    centres = np.asarray(
        [((j + 0.5) * CELL_M, (ROWS - i - 0.5) * CELL_M) for i in range(ROWS) for j in range(COLS)],
        dtype=float,
    )
    return Grid(
        vertices=vertices,
        cells=cells,
        centres=centres,
        engine="regular",
        shape=(ROWS, COLS),
        crs="EPSG:2154",
        center_kind="cell_center",
    )


def triangle_grid_of() -> Grid:
    """The same 5 x 4 cells, each quad split into two triangles, for the `msh` format."""
    quad = grid_of()
    triangles = []
    for row in quad.cells:
        a, b, c, d = row
        triangles += [[a, b, c], [a, c, d]]
    cells = np.asarray(triangles, dtype=np.int64)
    centres = quad.vertices[cells].mean(axis=1)
    return Grid(
        vertices=quad.vertices,
        cells=cells,
        centres=centres,
        engine="triangle",
        shape=None,
        crs=quad.crs,
        center_kind="vertex_mean",
    )


def time_of() -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """The 12 monthly periods of 2002: ends (epoch s), bounds (n, 2) and steady flags."""
    from hydromodpy import time as time_module

    axis = time_module.axis("2002-01-01", "2002-12-31", "1 month")
    ends = axis.ends.astype("datetime64[s]")
    bounds = np.column_stack([np.concatenate([[axis.start], ends[:-1]]), ends]).astype(
        "datetime64[s]"
    )
    return (
        ends.astype("int64"),
        bounds.astype("int64"),
        np.zeros(len(ends), dtype=np.int8),
    )


def catchment_fraction_of(n_cells: int = N_CELLS) -> np.ndarray:
    """1 on cells 0-9, 0.5 on 10-14, 0 beyond."""
    fraction = np.zeros(n_cells)
    fraction[:10] = 1.0
    fraction[10:15] = 0.5
    return fraction


def head_of(n_cells: int = N_CELLS) -> np.ndarray:
    """head[t, l, f] = 100 + 10 l + f, NaN on the inactive cells 16 and beyond."""
    ends, _, _ = time_of()
    n = len(ends)
    values = 100.0 + 10.0 * np.arange(N_LAYERS)[:, None] + np.arange(n_cells)[None, :]
    head = np.broadcast_to(values[None], (n, N_LAYERS, n_cells)).copy()
    head[:, :, 16:] = np.nan
    return head


def water_table_altitude_of(n_cells: int = N_CELLS) -> np.ndarray:
    """water_table_altitude[t, f] = 50 + t, NaN on the inactive cells 16 and beyond."""
    ends, _, _ = time_of()
    n = len(ends)
    values = np.broadcast_to(50.0 + np.arange(n)[:, None], (n, n_cells)).copy()
    values[:, 16:] = np.nan
    return values


def budget_recharge_of(n_cells: int = N_CELLS) -> np.ndarray:
    """budget_recharge[t, l, f] = (f + 1) * 2**-20 m3/s, NaN on the inactive cells."""
    ends, _, _ = time_of()
    n = len(ends)
    flux = (np.arange(n_cells) + 1.0) * 2.0**-20
    values = np.broadcast_to(flux[None, None, :], (n, N_LAYERS, n_cells)).copy()
    values[:, :, 16:] = np.nan
    return values


def zones_file(root: Path) -> Path:
    """`zones.gpkg` at the project root, with the polygons "upper" (y >= 25) and
    "lower" (y <= 25), so row 2 of the mesh is shared by half."""
    import geopandas as gpd
    from shapely.geometry import box

    frame = gpd.GeoDataFrame(
        {"name": ["upper", "lower"]},
        geometry=[box(0.0, 25.0, COLS * CELL_M, ROWS * CELL_M), box(0.0, 0.0, COLS * CELL_M, 25.0)],
        crs="EPSG:2154",
    )
    path = root / "zones.gpkg"
    # the cases of a campaign write it at the same time: each one writes its own, then moves it
    aside = path.with_name(f"{os.getpid()}.gpkg")
    frame.to_file(aside, driver="GPKG")
    return aside.replace(path)


def layers_of() -> dict:
    """The layers of the catchment, with the columns the delineation writes."""
    import geopandas as gpd
    from shapely.geometry import LineString, box

    return {
        "catchment": gpd.GeoDataFrame(
            {"FID": [1], "VALUE": [1.0]}, geometry=[box(0.0, 0.0, 30.0, 20.0)], crs="EPSG:2154"
        ),
        "stream_network": gpd.GeoDataFrame(
            {"FID": [1, 1], "STRM_VAL": [1.0, 2.0]},
            geometry=[
                LineString([(5.0, 45.0), (5.0, 25.0)]),
                LineString([(5.0, 25.0), (5.0, 5.0)]),
            ],
            crs="EPSG:2154",
        ),
    }


DEM = np.asarray([[1, 2, 3, 4], [5, 6, -32768, 7], [8, 9, 10, 11]], dtype=np.float32)


def write_terrain(store: FolderStore) -> None:
    """`terrain/watershed_dem`, laid out as the pipeline writes it."""
    path = "terrain/watershed_dem"
    store.write_array(f"{path}/x", np.arange(4) * 10.0 + 5.0, ("x",))
    store.write_array(f"{path}/y", 45.0 - np.arange(3) * 10.0, ("y",))
    attrs = {
        "transform": [10.0, 0.0, 0.0, 0.0, -10.0, 50.0],
        "crs": "EPSG:2154",
        "nodata": -32768.0,
        "missing_value": -32768.0,
    }
    store.write_array(f"{path}/values", DEM, ("y", "x"), attrs, fill_value=-32768.0)


def make_run(
    root: Path, name: str = "demo", grid: Grid | None = None, solutes: tuple[str, ...] = ()
) -> Run:
    """Write a sealed run folder under `<root>/runs/<name>` and open it."""
    from hydromodpy.mesh.layout import DIMENSIONS as MESH_DIMENSIONS
    from hydromodpy.mesh.layout import ugrid, ugrid_attrs

    run_folder = folder.open_run(root, name)
    path = run_folder.path
    atomic_write_text(path / "config.toml", CONFIG)
    grid = grid if grid is not None else grid_of()
    n_cells = grid.n_cells
    ends, bounds, steady = time_of()
    store = FolderStore(
        path, run_folder.run_id, n_cells=n_cells, n_layers=N_LAYERS, precision="exact"
    )

    from pyproj import CRS

    crs = CRS.from_user_input(grid.crs)
    cf = dict(crs.to_cf())
    cf["crs_wkt"] = crs.to_wkt()
    cf["epsg_code"] = crs.to_epsg()
    store.write_array("crs", np.zeros((), dtype="int32"), (), cf)

    arrays = ugrid(grid, crs_variable=False)
    attrs = ugrid_attrs(grid, crs_variable=True)
    group_attrs = attrs.pop("mesh")
    store.root().attrs.update(
        {
            "mesh_engine": group_attrs["engine"],
            "start_index": 0,
            "n_nodes": int(group_attrs["n_nodes"]),
            **({"structured_shape": [ROWS, COLS]} if grid.shape is not None else {}),
        }
    )
    topology = arrays.pop("topology")
    store.write_array("mesh", topology, (), attrs.pop("topology"))
    for array_name, values in arrays.items():
        item_attrs = dict(attrs.get(array_name, {}))
        if array_name in ("face_family", "face_zone"):
            item_attrs |= {"mesh": "mesh", "location": "face", "units": "1", "grid_mapping": "crs"}
        store.write_array(array_name, values, MESH_DIMENSIONS.get(array_name, ()), item_attrs)

    store.write_time(ends, bounds, steady)
    activity = np.ones((N_LAYERS, n_cells), dtype=np.int8)
    activity[:, 16:] = 0
    store.write_field("cell_area", np.asarray(grid.area, dtype=float))
    store.write_field("catchment_fraction", catchment_fraction_of(n_cells))
    store.write_field("cell_activity", activity)
    store.write_field("ground_altitude", np.full(n_cells, 60.0))
    top = np.full((N_LAYERS, n_cells), 60.0) - 10.0 * np.arange(N_LAYERS)[:, None]
    store.write_field("layer_top", top)
    store.write_field("layer_bottom", top - 10.0)
    store.write_field("head", head_of(n_cells))
    store.write_field("water_table_altitude", water_table_altitude_of(n_cells))
    store.write_field("budget_recharge", budget_recharge_of(n_cells))

    for k, solute in enumerate(solutes):
        values = np.where(np.isnan(head_of(n_cells)), np.nan, k + 1.0)
        store.write_field("concentration", values, species=solute)
    write_terrain(store)
    for layer, frame in layers_of().items():
        write_layer(run_folder.path, layer, frame)
    store.write_table(
        "records",
        pd.DataFrame(
            {
                "variable": "discharge",
                "station_id": "NANCON",
                "time": pd.to_datetime(["2002-01-15", "2002-03-15"], utc=True),
                "value": [1.5, 2.5],
                "unit": "m3 s-1",
                "source": "observed",
                "x": 5.0,
                "y": 45.0,
            }
        ),
    )

    times = pd.to_datetime(ends.astype("datetime64[s]").astype("int64"), unit="s", utc=True)
    store.write_table(
        "timeseries",
        pd.DataFrame(
            {
                "station_id": ["NANCON"] * len(times) + ["LAKE1"] * len(times),
                "variable": ["discharge"] * len(times) + ["stage"] * len(times),
                "source": ["model"] * len(times) + ["model"] * len(times),
                "component": [""] * (2 * len(times)),
                "timestep": list(range(len(times))) * 2,
                "time": list(times) * 2,
                "value": [2.0] * len(times) + [20.0 + t for t in range(len(times))],
                "unit": ["m3 s-1"] * len(times) + ["m"] * len(times),
            }
        ),
    )
    store.write_table(
        "stations",
        pd.DataFrame(
            {
                "station_id": ["NANCON", "F4"],
                "kind": ["gauge", "piezometer"],
                "name": ["Nancon outlet", "F4"],
                "x": [5.0, 25.0],
                "y": [45.0, 15.0],
                "layer": [0, 1],
                "face": [0, 14],
            }
        ),
    )
    store.write_table(
        "budgets",
        pd.DataFrame(
            {
                "timestep": [0, 1],
                "zone_id": ["catchment", "catchment"],
                "term": ["budget_recharge", "budget_drain"],
                "flux_in": [1.0e-4, 0.0],
                "flux_out": [0.0, 2.5e-5],
                "unit": ["m3 s-1", "m3 s-1"],
            }
        ),
    )
    identity.write_provenance(path, {"origin": "test", "inputs": [], "chain": None})
    folder.seal(run_folder)
    zones_file(root)
    return open(path)
