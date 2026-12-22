"""FAIR and UGRID-1.0 compliance of a run folder opened without HydroModPy.

Runs a small project once and checks that `xugrid.open_zarr`
opens `fields.zarr` at its root directly, that every UGRID/CF/CRS attribute is valid,
that `to_netcdf` then `xugrid.open_dataset` preserves every stored field value, that
cell areas and total `budget_recharge` agree with `tables/budgets.parquet`, and that
every Parquet column carries its unit metadata and format footer.
"""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pandas as pd
import pyarrow.parquet as pq
import pyproj
import pytest
import xugrid as xu
import zarr

from hydromodpy.pipeline.run import run
from hydromodpy.store import FORMAT, TABLES
from tests.small_project import small


@pytest.fixture(scope="module")
def demo_run(tmp_path_factory):
    """One run for all the checks."""
    return run(small(tmp_path_factory.mktemp("fair_store")))


def test_xugrid_opens_root_directly_with_valid_ugrid_topology(demo_run):
    store_path = demo_run.path / "fields.zarr"
    root = zarr.open_group(str(store_path), mode="r")
    assert root.attrs["format"] == FORMAT
    assert "UGRID-1.0" in root.attrs["Conventions"]
    assert "CF-1.11" in root.attrs["Conventions"]
    assert "ACDD-1.3" in root.attrs["Conventions"]
    assert not isinstance(root.attrs["dated"], bool)

    topo = dict(root["mesh"].attrs)
    assert topo["cf_role"] == "mesh_topology"
    assert topo["topology_dimension"] == 2
    assert topo["node_coordinates"] == "node_x node_y"
    assert topo["face_node_connectivity"] == "face_node_connectivity"
    assert topo["face_coordinates"] == "face_x face_y"
    assert topo["edge_node_connectivity"] == "edge_node_connectivity"
    assert topo["edge_face_connectivity"] == "edge_face_connectivity"
    assert topo["face_dimension"] == "face"
    assert topo["edge_dimension"] == "edge"
    assert topo["grid_mapping"] == "crs"

    # Every polygon ring must be anticlockwise (positive signed shoelace area).
    x = np.asarray(root["node_x"][:])
    y = np.asarray(root["node_y"][:])
    fnc = np.asarray(root["face_node_connectivity"][:])
    for row in fnc:
        idx = row[row >= 0]
        px, py = x[idx] - x[idx[0]], y[idx] - y[idx[0]]
        signed_double = np.sum(px * np.roll(py, -1) - np.roll(px, -1) * py)
        assert signed_double > 0.0

    uds = xu.open_zarr(str(store_path), consolidated=False)
    assert uds.ugrid.grid.n_face == demo_run.grid().n_cells
    assert uds.ugrid.grid.n_node == demo_run.grid().vertices.shape[0]
    assert uds.ugrid.crs["mesh"] == pyproj.CRS.from_cf(dict(root["crs"].attrs))


def test_every_cell_field_carries_cf_ugrid_attributes_and_no_forbidden_ones(demo_run):
    root = zarr.open_group(str(demo_run.path / "fields.zarr"), mode="r")
    # water_table_altitude is stored; water_table_depth and seepage_mask are derived at read.
    assert "water_table_altitude" in root
    assert "water_table_depth" not in root
    assert "seepage_mask" not in root
    for required in (
        "time",
        "time_bounds",
        "period_steady",
        "cell_activity",
        "layer_top",
        "layer_bottom",
        "ground_altitude",
        "cell_area",
        "catchment_fraction",
        "drain_altitude",
        "descent_receiver",
    ):
        assert required in root, required
    assert "terrain" in root and "watershed_dem" in root["terrain"]
    for member in ("values", "x", "y", "crs"):
        assert member in root["terrain"]["watershed_dem"]

    # No boolean attributes anywhere at root or on arrays (NetCDF4 rejects booleans).
    assert not any(isinstance(v, bool) for v in root.attrs.values())
    for name, member in root.members():
        if not isinstance(member, zarr.Array):
            continue
        attrs = dict(member.attrs)
        assert not any(isinstance(v, bool) for v in attrs.values()), name
        assert "coordinates" not in attrs, name
        assert "valid_min" not in attrs, name
        dims = member.metadata.dimension_names or ()
        if "face" in dims and name not in ("face", "face_x", "face_y", "face_node_connectivity"):
            assert attrs.get("mesh") == "mesh", name
            assert attrs.get("location") == "face", name
            assert attrs.get("grid_mapping") == "crs", name
            assert attrs.get("units"), name
            assert attrs.get("standard_name") or attrs.get("long_name"), name


def test_netcdf_roundtrip_preserves_values_and_crs(demo_run, tmp_path):
    store_path = demo_run.path / "fields.zarr"
    uds = xu.open_zarr(str(store_path), consolidated=False)
    nc_path = tmp_path / "demo.nc"
    uds.ugrid.to_netcdf(str(nc_path))
    reopened = xu.open_dataset(str(nc_path))
    try:
        for var in ("head", "water_table_altitude", "budget_recharge", "budget_drain", "cell_area"):
            np.testing.assert_array_equal(
                np.asarray(uds[var].values), np.asarray(reopened[var].values), err_msg=var
            )
        assert reopened.ugrid.crs["mesh"] == uds.ugrid.crs["mesh"]
    finally:
        reopened.close()


def test_crs_reads_with_pyproj_from_cf(demo_run):
    root = zarr.open_group(str(demo_run.path / "fields.zarr"), mode="r")
    crs_attrs = dict(root["crs"].attrs)
    assert "crs_wkt" in crs_attrs
    assert "epsg_code" in crs_attrs
    parsed = pyproj.CRS.from_cf(crs_attrs)
    assert parsed == pyproj.CRS.from_user_input(demo_run.grid().crs)


def test_cell_areas_and_budget_recharge_match_budgets_table(demo_run):
    store_path = demo_run.path / "fields.zarr"
    uds = xu.open_zarr(str(store_path), consolidated=False)
    np.testing.assert_allclose(uds.ugrid.grid.area, np.asarray(uds["cell_area"].values), rtol=1e-12)
    budgets = pd.read_parquet(demo_run.path / "tables" / "budgets.parquet")
    rch_rows = budgets[(budgets["zone_id"] == "domain") & (budgets["term"] == "budget_recharge")]
    assert len(rch_rows) == 12
    from_field = np.nansum(uds["budget_recharge"].values.astype(np.float64), axis=(1, 2))
    np.testing.assert_allclose(
        from_field, rch_rows.sort_values("timestep")["flux_in"], rtol=1e-4, atol=1e-12
    )


def test_every_parquet_table_has_format_and_column_units(demo_run):
    tables_dir = demo_run.path / "tables"
    parquet_files = sorted(tables_dir.glob("*.parquet"))
    assert parquet_files
    for file in parquet_files:
        schema = pq.read_schema(file)
        assert schema.metadata is not None
        assert schema.metadata.get(b"hmp.format") == str(FORMAT).encode(), file.name
        if file.stem in TABLES:
            for col in schema:
                assert col.metadata is not None and col.metadata.get(b"unit"), (
                    f"{file.name}:{col.name} has no unit metadata"
                )
    final_state = zarr.open_group(str(demo_run.path / "final_state.zarr"), mode="r")
    assert final_state.attrs["format"] == FORMAT
    assert final_state["head"].dtype == np.float64


def test_final_state_matches_lakes_by_id_and_refuses_mismatch(tmp_path):
    from hydromodpy.errors import ConfigError
    from hydromodpy.runs.restart import state_of
    from hydromodpy.runs.zarr_store import FolderStore

    store = FolderStore(tmp_path, "r1", n_cells=2, n_layers=1)
    store.write_state("head", np.array([[10.0, 11.0]]), dimension_names=("layer", "face"))
    store.write_state("lake", np.array(["lake_b", "lake_a"], dtype=str), dimension_names=("lake",))
    store.write_state("lake_stage", np.array([20.0, 15.0]), {"units": "m"}, ("lake",))

    run = SimpleNamespace(path=tmp_path, name="r1", run_id="r1")
    state = state_of(run, ["lake_a", "lake_b"])
    assert state.lake_stages == {"lake_a": 15.0, "lake_b": 20.0}

    with pytest.raises(ConfigError, match="lake_a.*lake_c"):
        state_of(run, ["lake_a", "lake_c"])


def test_multiple_solutes_and_particle_transports_coexist(tmp_path):
    from hydromodpy.runs.zarr_store import FolderStore
    from hydromodpy.solvers.transport import (
        Tracks,
        write_concentration,
        write_tracks,
    )

    store = FolderStore(tmp_path, "r1", n_cells=3, n_layers=1)
    store.write_time(np.array([86400], dtype=np.int64))
    write_concentration(
        store,
        "NO3",
        1,
        lambda _k: np.array([[1.0, 2.0, 3.0]]),
        transport_name="modflow6_gwt",
    )
    write_concentration(
        store,
        "Cl-",
        1,
        lambda _k: np.array([[4.0, 5.0, 6.0]]),
        transport_name="mt3dms",
    )
    root = zarr.open_group(str(tmp_path / "fields.zarr"), mode="r")
    assert root["concentration_no3"].attrs["solute"] == "NO3"
    assert root["concentration_no3"].attrs["transport"] == "modflow6_gwt"
    assert root["concentration_cl"].attrs["solute"] == "Cl-"
    assert root["concentration_cl"].attrs["transport"] == "mt3dms"
    final = zarr.open_group(str(tmp_path / "final_state.zarr"), mode="r")
    assert final["concentration_no3"].dtype == np.float64
    assert final["concentration_cl"].dtype == np.float64

    tracks = Tracks(
        x=np.array([[0.0, 10.0]]),
        y=np.array([[0.0, 0.0]]),
        z=np.array([[5.0, 4.5]]),
        time=np.array([[0.0, 3600.0]]),
    )
    write_tracks(store, tracks, transport_name="modflow6_prt")
    write_tracks(store, tracks, transport_name="modpath")
    table = pd.read_parquet(tmp_path / "tables" / "particle_tracks.parquet")
    assert set(table["transport"]) == {"modflow6_prt", "modpath"}
    assert table["time"].max() == 3600.0


def test_anticlockwise_faces_and_water_table_altitude_and_memory_query(demo_run):
    from hydromodpy.budget import water_table_altitude
    from hydromodpy.pipeline.fields import anticlockwise_faces
    from hydromodpy.runs.catalog import query

    # Clockwise quad + clockwise triangle padded with -1 -> both flipped anticlockwise.
    verts = np.array([[0.0, 0.0], [0.0, 1.0], [1.0, 1.0], [1.0, 0.0]])
    cw = np.array([[0, 1, 2, 3], [0, 1, 2, -1]], dtype=np.int32)
    ccw = anticlockwise_faces(verts, cw)
    assert ccw[0].tolist() == [3, 2, 1, 0]
    assert ccw[1].tolist() == [2, 1, 0, -1]

    # Top layer dry (head <= botm) in cell 0, wet in cell 1, all dry in cell 2.
    head = np.array([[[4.0, 12.0, np.nan], [8.0, 11.0, 0.0]]])
    botm = np.array([[5.0, 5.0, 5.0], [0.0, 0.0, 0.0]])
    wt = water_table_altitude(head, botm)
    assert wt[0, 0] == 8.0 and wt[0, 1] == 12.0 and np.isnan(wt[0, 2])

    project_root = demo_run.path.parent.parent
    df = query(project_root, "select count(distinct run_id) as n from budgets")
    assert int(df["n"].iloc[0]) == 1
    assert not (project_root / ".hmp" / "index.duckdb").exists()
