"""The fields computed at read (`runs/derive.py`), on a hand-made sealed run.

The bench is the 5 x 4 mesh of 10 m cells of `run_folders` (20 cells, 3 layers, 12 monthly
periods of 2002), with a southward ground `60 - 12 * row - 2 * col` so every cell drains to
the outlet cell 19, a hole of inactive cells (5 and 6), and a mapped line along column 3.
The stored fields are written with `precision="exact"`, so every derived value is computed
by hand here:

- `water_table_altitude[t, f] = 50 + t`, `ground_altitude` as above, so
  `water_table_depth = max(ground - 50 - t, 0)` and `seepage_mask = 1` where `50 + t >= ground`.
- `budget_drain[t, l, f] = -(f + 1) * 2**-20` (m3/s, negative leaves the aquifer; with
  `release_axis=True` only on the mapped column), with a
  no-flux marker `-9999` in layer 0 of cell 0 and an inflow `+5e-7` in layer 1 of cell 9,
  so `drain_outflow[t, f] = 3 * (f + 1) * 2**-20`, `2 * 2**-20` at cell 0 and `20 * 2**-20`
  at cell 9.
- `descent_receiver` walks south, and east along the last row, so the accumulated outflow
  of cell 16 is the sum over column 0 and of cell 19 over the whole mesh.
- `concentration[t, l, f] = (l + 1) * 1e-3` kg m-3, so the seepage concentration of a normal
  cell is the mean `2e-3` over its three releasing layers.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
import xarray as xr

from hydromodpy.fields import FIELDS
from hydromodpy.io import atomic_write_text
from hydromodpy.runs import folder, identity
from hydromodpy.runs.derive import DERIVED
from hydromodpy.runs.run import Run, open
from hydromodpy.runs.zarr_store import FolderStore, write_layer
from tests.unit.run_folders import CELL_M, COLS, CONFIG, ROWS, grid_of, time_of

N_CELLS = ROWS * COLS
N_LAYERS = 3
HOLE = (5, 6)
OUTLET = 19
AXIS = (3, 7, 11, 15, 19)  # column 3, the mapped line
SENTINEL_CELL = 0
INFLOW_CELL = 9


def ground_of() -> np.ndarray:
    """60 - 12 * row - 2 * col, so the steepest descent walks south, then east on row 4."""
    ground = np.zeros(N_CELLS)
    for face in range(N_CELLS):
        row, col = divmod(face, COLS)
        ground[face] = 60.0 - 12.0 * row - 2.0 * col
    return ground


def receiver_of() -> np.ndarray:
    """South neighbour, east neighbour on the last row, -1 at the outlet."""
    receiver = np.full(N_CELLS, -1, dtype=np.int64)
    for face in range(N_CELLS):
        row, col = divmod(face, COLS)
        if row < ROWS - 1:
            receiver[face] = face + COLS
        elif col < COLS - 1:
            receiver[face] = face + 1
    return receiver


def make_derive_run(
    root: Path, name: str = "demo", seasonal: bool = False, release_axis: bool = False
) -> Run:
    """Write a sealed run folder under `<root>/runs/<name>` and open it."""
    from pyproj import CRS

    from hydromodpy.mesh.layout import DIMENSIONS as MESH_DIMENSIONS
    from hydromodpy.mesh.layout import ugrid, ugrid_attrs

    run_folder = folder.open_run(root, name)
    path = run_folder.path
    atomic_write_text(path / "config.toml", CONFIG)
    grid = grid_of()
    ends, bounds, steady = time_of()
    store = FolderStore(
        path, run_folder.run_id, n_cells=N_CELLS, n_layers=N_LAYERS, precision="exact"
    )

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
            "structured_shape": [ROWS, COLS],
            "mean_recharge_m_s": 1.0e-9,
        }
    )
    topology = arrays.pop("topology")
    store.write_array("mesh", topology, (), attrs.pop("topology"))
    for array_name, values in arrays.items():
        store.write_array(
            array_name, values, MESH_DIMENSIONS.get(array_name, ()), dict(attrs.get(array_name, {}))
        )

    store.write_time(ends, bounds, steady)
    ground = ground_of()
    n = len(ends)
    activity = np.ones((N_LAYERS, N_CELLS), dtype=np.int8)
    for hole in HOLE:
        activity[:, hole] = 0
    head = np.broadcast_to(
        (100.0 + 10.0 * np.arange(N_LAYERS)[:, None] + np.arange(N_CELLS)[None, :])[None],
        (n, N_LAYERS, N_CELLS),
    ).copy()
    water_table = np.broadcast_to(50.0 + np.arange(n)[:, None], (n, N_CELLS)).copy()
    drain = np.broadcast_to(
        (-(np.arange(N_CELLS) + 1.0) * 2.0**-20)[None, None, :], (n, N_LAYERS, N_CELLS)
    ).copy()
    if release_axis:
        drain *= np.isin(np.arange(N_CELLS), AXIS)[None, None, :]
    if seasonal:
        drain *= (np.arange(n) % 2 == 1)[:, None, None]
    drain[:, 0, SENTINEL_CELL] = -9999.0  # a no-flux marker, never a flux
    drain[:, 1, INFLOW_CELL] = 5.0e-7  # an inflow adds nothing to the outflow
    recharge = np.zeros((n, N_LAYERS, N_CELLS))
    recharge[:, 0, :] = 1.0e-9 * CELL_M * CELL_M
    concentration = np.broadcast_to(
        ((np.arange(N_LAYERS) + 1.0) * 1.0e-3)[:, None][None], (n, N_LAYERS, N_CELLS)
    ).copy()
    for array in (head, drain, recharge, concentration):
        for hole in HOLE:
            array[:, :, hole] = np.nan
    for hole in HOLE:
        water_table[:, hole] = np.nan

    store.write_field("cell_area", np.full(N_CELLS, CELL_M * CELL_M))
    store.write_field("catchment_fraction", np.ones(N_CELLS))
    store.write_field("cell_activity", activity)
    store.write_field("ground_altitude", ground)
    top = np.full((N_LAYERS, N_CELLS), 60.0) - 10.0 * np.arange(N_LAYERS)[:, None]
    store.write_field("layer_top", top)
    store.write_field("layer_bottom", top - 10.0)
    store.write_field("head", head)
    store.write_field("water_table_altitude", water_table)
    store.write_field("budget_recharge", recharge)
    store.write_field("budget_drain", drain)
    store.write_field("recharge_rate", np.full((n, N_CELLS), 1.0e-9))
    store.write_field("concentration", concentration, species="NO3")
    store.write_field("descent_receiver", receiver_of())
    store.root()["descent_receiver"].attrs.update(
        {"outlet_face": OUTLET, "adjacency": "shared_nodes"}
    )
    surface = ground.copy()
    for hole in HOLE:
        surface[hole] = np.nan
    store.write_array(
        "descent_surface", surface, ("face",), {"units": "m", "long_name": "Filled surface"}
    )
    open_water = np.zeros(N_CELLS, dtype=bool)
    open_water[11] = True
    store.write_array("open_water", open_water, ("face",), {"units": "1"})

    import geopandas as gpd
    from shapely.geometry import LineString, box

    from hydromodpy.terrain.streams import table_name

    line = LineString([(35.0, 45.0), (35.0, 5.0)])
    frame = gpd.GeoDataFrame({"FID": [1], "STRM_VAL": [1.0]}, geometry=[line], crs=grid.crs)
    write_layer(path, table_name("reference"), frame)
    write_layer(
        path,
        "catchment",
        gpd.GeoDataFrame(
            {"value": [1.0]}, geometry=[box(0, 0, COLS * CELL_M, ROWS * CELL_M)], crs=grid.crs
        ),
    )
    identity.write_provenance(path, {"origin": "test", "inputs": []})
    folder.seal(run_folder)
    return open(path)


@pytest.fixture
def run(scratch: Path) -> Run:
    return make_derive_run(scratch)


def test_every_read_field_is_in_the_registry():
    assert set(DERIVED) == {name for name, spec in FIELDS.items() if spec.derived_by == "read"}


def test_the_run_lists_the_derived_fields_as_derived(run: Run):
    listed = run.fields().set_index("field")["source"]
    assert {listed[name] for name in DERIVED} == {"derived"}


def test_water_table_depth_is_clipped_at_zero(run: Run):
    depth = run.field("water_table_depth")
    assert depth.dims == ("time", "face")
    ground = ground_of()
    expected = np.maximum(ground[None, :] - (50.0 + np.arange(12))[:, None], 0.0)
    expected[:, HOLE] = np.nan  # a dry cell keeps its NaN
    np.testing.assert_allclose(depth.values, expected)


def test_seepage_mask_outcrops_where_the_water_table_reaches_the_ground(run: Run):
    mask = run.field("seepage_mask")
    ground = ground_of()
    expected = ((50.0 + np.arange(12))[:, None] >= ground[None, :]).astype("float64")
    expected[:, HOLE] = 0.0  # a dry cell compares False
    np.testing.assert_array_equal(mask.values, expected)


def test_drain_outflow_sums_the_layers_and_ignores_markers_and_inflows(run: Run):
    outflow = run.field("drain_outflow")
    expected = np.broadcast_to(3.0 * (np.arange(N_CELLS) + 1.0) * 2.0**-20, (12, N_CELLS)).copy()
    expected[:, SENTINEL_CELL] = 2.0 * 2.0**-20
    expected[:, INFLOW_CELL] = 2.0 * (INFLOW_CELL + 1.0) * 2.0**-20
    expected[:, HOLE] = 0.0  # no drain stored there: no flux
    np.testing.assert_allclose(outflow.values, expected)


def test_groundwater_release_reads_the_release_terms(run: Run):
    release = run.field("groundwater_release")
    np.testing.assert_allclose(release.values, run.field("drain_outflow").values)


def test_the_release_and_the_seepage_read_every_term_the_run_holds():
    """Two layers, one cell: the drain takes 2, the stream 3, the lake gives 4 back."""

    def term(*layers: float) -> xr.DataArray:
        return xr.DataArray(np.array(layers, float)[None, :, None], dims=("time", "layer", "face"))

    terms = {
        "budget_drain": term(-2.0, 0.0),
        "budget_stream": term(0.0, -3.0),
        "budget_lake": term(4.0, 0.0),
    }
    assert float(DERIVED["groundwater_release"].compute(terms)[0, 0]) == 5.0
    solute = term(1.0, 6.0)
    mixed = DERIVED["seepage_concentration"].compute(solute, terms)
    assert float(mixed[0, 0]) == pytest.approx((2.0 * 1.0 + 3.0 * 6.0) / 5.0)
    assert float(DERIVED["seepage_mass_flow"].compute(solute, terms)[0, 0]) == 20.0


def test_the_seepage_follows_the_drain_band_and_the_excess_of_the_solver():
    table = xr.DataArray([[9.9, 9.4]], dims=("time", "face"))
    ground = xr.DataArray([10.0, 10.0], dims=("face",), attrs={"drain_band_depth": 1.0})
    assert DERIVED["seepage_mask"].compute(table, ground, {}).values.tolist() == [[1.0, 0.0]]
    excess = xr.DataArray([[0.0, -1e-9]], dims=("time", "face"))
    said = DERIVED["seepage_mask"].compute(table, ground, {"budget_surface_excess": excess})
    assert said.values.tolist() == [[0.0, 1.0]]


def test_a_solute_is_asked_of_the_concentration_alone(run: Run):
    np.testing.assert_array_equal(
        run.field("seepage_mass_flow", solute="NO3").values, run.field("seepage_mass_flow").values
    )


def test_the_accumulation_follows_the_stored_descent(run: Run):
    accumulated = run.field("drain_outflow_accumulated")
    outflow = run.field("drain_outflow").values
    # cell 16 is the outlet of column 0: it carries its own outflow plus cells 0, 4, 8, 12
    column_0 = [0, 4, 8, 12, 16]
    np.testing.assert_allclose(accumulated[0, 16], outflow[0, column_0].sum())
    # the outlet cell 19 carries the whole mesh, minus the cells cut off by the hole:
    # cells 1 and 2 drain into the inactive cells 5 and 6, which are off the graph
    np.testing.assert_allclose(
        accumulated[0, OUTLET], outflow[0].sum() - outflow[0, 1] - outflow[0, 2]
    )
    assert np.isnan(accumulated.values[:, HOLE]).all()
    release_accumulated = run.field("groundwater_release_accumulated")
    np.testing.assert_allclose(release_accumulated.values, accumulated.values)


def test_seepage_concentration_is_flow_weighted_over_the_layers(run: Run):
    concentration = run.field("seepage_concentration")
    assert concentration.dims == ("time", "face")
    assert concentration.attrs["solute"] == "NO3"
    # a normal cell releases from its three layers of 1, 2, 3 mg/L: the mean is 2 mg/L
    np.testing.assert_allclose(concentration.values[:, 19], 2.0e-3)
    # cell 0 releases from layers 1 and 2 only (layer 0 holds the no-flux marker)
    np.testing.assert_allclose(concentration.values[:, SENTINEL_CELL], 2.5e-3)
    # cell 9 releases from layers 0 and 2 only (layer 1 is an inflow)
    np.testing.assert_allclose(concentration.values[:, INFLOW_CELL], 2.0e-3)


def test_seepage_mass_flow_multiplies_each_layer_by_its_concentration(run: Run):
    mass = run.field("seepage_mass_flow")
    expected = np.broadcast_to(6.0e-3 * (np.arange(N_CELLS) + 1.0) * 2.0**-20, (12, N_CELLS)).copy()
    expected[:, SENTINEL_CELL] = 5.0e-3 * 2.0**-20
    expected[:, INFLOW_CELL] = 4.0e-3 * (INFLOW_CELL + 1.0) * 2.0**-20
    expected[:, HOLE] = 0.0
    np.testing.assert_allclose(mass.values, expected)


def test_seepage_mass_cumulates_the_mass_flow_with_the_period_lengths(run: Run):
    cumulated = run.field("seepage_mass")
    mass = run.field("seepage_mass_flow").values
    ends = np.arange("2002-01-01", "2003-01-01", dtype="datetime64[M]")
    lengths_s = (
        np.diff(np.append(ends, np.datetime64("2003-01-01"))).astype("timedelta64[s]").astype(float)
    )
    expected = np.cumsum(mass * lengths_s[:, None], axis=0)
    np.testing.assert_allclose(cumulated.values, expected)
    # January is 31 days: the first step carries 31 * 86400 s of mass
    np.testing.assert_allclose(cumulated.values[0, 19], mass[0, 19] * 31.0 * 86400.0)
