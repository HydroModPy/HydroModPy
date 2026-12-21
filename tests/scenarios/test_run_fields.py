"""The demo run writes its static fields beside the heads: the mesh group, the geographic rasters, the descent.

Every stored array is checked against the Model it comes from, and the attributes the
store promises (the idomain activity flags, the basin rule and version, the raster CRS as
CF grid-mapping) are checked for what they say.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np

from hydromodpy.pipeline.run import run_file

PROJECTS = Path(__file__).parent / "projects"


def _group(run_folder: Path):
    import zarr

    return zarr.open_group(str(run_folder / "fields.zarr"), mode="r")


def read_key(run_folder: Path, key: str) -> np.ndarray:
    """One array of the run store by its oracle key (`mesh|descent_receiver`, `head`, ...)."""
    import zarr

    path = key.replace("|", "/")
    if path.startswith("final_state/"):
        group = zarr.open_group(str(run_folder / "final_state"), mode="r")
        array = group[path.split("/", 1)[1]]
    else:
        array = _group(run_folder)[path]
    return np.asarray(array[()] if array.shape == () else array[:])


def read_attrs(run_folder: Path, key: str) -> dict:
    """The attributes of one array of the run store."""
    group = _group(run_folder)
    array = group[key.replace("|", "/")]
    return dict(array.attrs)


def test_the_demo_run_writes_its_static_fields(scratch):
    import shutil

    shutil.copy(PROJECTS / "demo_mf6.toml", scratch / "project.toml")
    result = run_file(scratch / "project.toml")
    model = result.model
    grid = model.grid

    folder = result.folder
    top = np.asarray(model.column.top, dtype=np.float64).reshape(-1)
    interfaces = np.vstack([top.reshape(1, -1), np.atleast_2d(model.column.botm)])
    assert np.array_equal(read_key(folder, "mesh/face_x"), np.asarray(grid.centres[:, 0]))
    assert read_key(folder, "mesh/face_node_connectivity").dtype == np.int32
    assert read_key(folder, "mesh/topography").dtype == np.float64
    assert np.array_equal(read_key(folder, "mesh/topography"), top)
    assert np.array_equal(read_key(folder, "mesh/z_interfaces"), interfaces)
    assert np.array_equal(
        read_key(folder, "mesh/layer_thickness"), interfaces[:-1] - interfaces[1:]
    )
    assert np.array_equal(
        read_key(folder, "mesh/idomain"), np.asarray(model.column.idomain, "int8")
    )
    assert np.array_equal(
        read_key(folder, "mesh/descent_receiver"), np.asarray(model.descent.receiver)
    )
    assert np.array_equal(
        read_key(folder, "mesh/descent_surface"), np.asarray(model.descent.surface)
    )
    assert np.array_equal(
        read_key(folder, "mesh/open_water"), np.asarray(model.descent.lake_of) >= 0
    )
    assert read_key(folder, "mesh/descent_dam_foot").dtype == np.int64
    assert read_key(folder, "geographic/watershed_dem").shape == (20, 20)
    assert read_key(folder, "geographic/watershed_dem_x").shape == (20,)
    assert read_key(folder, "crs").dtype == np.int32
    assert read_key(folder, "mesh/crs").dtype == np.int32
    # The demo is a synthetic site, so the basin is found by the largest-basin rule and
    # no catchment fraction is stored.
    assert "mesh/catchment_fraction" not in _group(folder)["mesh"]
    basin_attrs = read_attrs(folder, "mesh/descent_basin")
    assert basin_attrs["basin_rule"] == "largest_basin"
    assert basin_attrs["basin_version"] == 1
    assert basin_attrs["basin_area_m2"] > 0.0
    # idomain carries the MODFLOW activity flags, as integers with their fill value
    idomain_attrs = read_attrs(folder, "mesh/idomain")
    assert idomain_attrs["flag_values"] == [-1, 0, 1]
    assert idomain_attrs["flag_meanings"] == "pass_through inactive active"
    assert idomain_attrs["_FillValue"] == -128
    # the CRS is written as CF grid-mapping attributes, on the root and on each raster
    root_crs = read_attrs(folder, "crs")
    assert root_crs["grid_mapping_name"] and root_crs["crs_wkt"]
    raster = read_attrs(folder, "geographic/watershed_dem")
    assert raster["grid_mapping"] == "watershed_dem_crs"
    from pyproj import CRS

    crs_attrs = read_attrs(folder, "geographic/watershed_dem_crs")
    assert CRS.from_cf(crs_attrs) == CRS.from_user_input(raster["crs"])
