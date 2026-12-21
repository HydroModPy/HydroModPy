"""The demo run writes its static fields beside the heads: the mesh group, the geographic rasters, the descent.

The values are compared to the oracle snapshot of the demo; the attributes the v2 stamps
(the basin rule, the idomain sentinel, the raster CRS) are compared to the raw v2 run store,
where the oracle keeps them.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from hydromodpy.pipeline.run import run_file

PROJECTS = Path(__file__).parent / "projects"
ORACLE = Path(
    "/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21/oracle/cases/projects/demo_transient/demo_mf6"
)
V2_RUN = Path(
    "/home/bb/.cache/hmp-cible-oracle/runs/projects/demo_transient/projects/example/runs/demo_mf6/fields.zarr"
)

# Attributes the v2 stamps on these arrays, checked key by key against the raw v2 run.
V2_ATTR_KEYS = {
    "mesh/idomain": ("_FillValue", "missing_value", "flag_values", "flag_meanings"),
    "mesh/descent_basin": (
        "long_name",
        "descent_outlet",
        "basin_rule",
        "basin_area_m2",
        "basin_seeded_at_outlet",
        "basin_version",
    ),
    "geographic/watershed_dem_crs": None,  # the whole attribute set, exactly
}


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
    # The demo is a synthetic site, so the v2 finds the basin by the largest-basin
    # rule and stores no catchment fraction.
    assert "mesh/catchment_fraction" not in _group(folder)["mesh"]
    assert read_attrs(folder, "mesh/descent_basin")["basin_rule"] == "largest_basin"

    if not (ORACLE / "fields.npz").is_file():
        pytest.skip("the oracle snapshot of the demo is not on this machine")
    ref = np.load(ORACLE / "fields.npz")
    for key in ref.files:
        mine = read_key(folder, key)
        theirs = ref[key]
        assert mine.dtype == theirs.dtype and mine.shape == theirs.shape, key
        assert np.array_equal(mine, theirs, equal_nan=mine.dtype.kind == "f"), key

    if not V2_RUN.is_dir():
        pytest.skip("the raw v2 run of the demo is not on this machine")
    import zarr

    v2_group = zarr.open_group(str(V2_RUN), mode="r")
    for key, keys in V2_ATTR_KEYS.items():
        mine = read_attrs(folder, key)
        theirs = dict(v2_group[key.replace("|", "/")].attrs)
        if keys is None:
            assert mine == theirs, key
        else:
            for attr in keys:
                assert mine.get(attr) == theirs.get(attr), f"{key}: {attr}"
