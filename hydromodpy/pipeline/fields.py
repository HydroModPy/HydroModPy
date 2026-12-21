"""The static fields a run writes beside the heads: the mesh group, the geographic rasters, the descent.

The solver writes the time-varying fields and the derived properties; this step writes
what the run knows around them, with the names, dtypes, dims and attributes of the v2:
the UGRID `mesh/` group with the vertical arrays of the column, the descent of the model
under `mesh/descent_*`, the rasters of the geographic step under `geographic/` and the
CRS. v2: `results/zarr_store/geometry_writer.py`, `solver/modflow_common/descent_store.py`,
`catchment/preprocess/store_ingestion.py`, `workflow/steps/run_outputs.py`.
"""

from __future__ import annotations

import numpy as np

from hydromodpy.fields import FIELDS
from hydromodpy.grid import Grid, geometry
from hydromodpy.mesh.layout import DIMENSIONS as MESH_DIMENSIONS
from hydromodpy.mesh.layout import ugrid, ugrid_attrs
from hydromodpy.model import Model
from hydromodpy.runs.zarr_store import FolderStore, blosc
from hydromodpy.terrain.delineate import STORED_RASTERS, geographic_fields
from hydromodpy.terrain.dem import Site
from hydromodpy.terrain.routing import resolve_diagonal_neighbors

RASTER_NODATA = -9999.0
"""No-data value of a geographic raster that declares none (the v2 RASTER_NODATA)."""

BASIN_VERSION = 1
"""Version of the basin rule, stored with the basin (v2 BASIN_VERSION)."""

ROOT_CRS_KEYS = (
    "grid_mapping_name",
    "crs_wkt",
    "epsg_code",
    "semi_major_axis",
    "inverse_flattening",
)
"""Attributes the root `crs` variable carries, the ones `write_crs` of the v2 keeps."""

Z_INTERFACE_ATTRS: dict[str, object] = {
    "long_name": "Altitude of layer interfaces",
    "units": "m",
    "standard_name": "altitude",
    "positive": "up",
}

IDOMAIN_FLAGS: dict[str, object] = {
    "_FillValue": -128,
    "missing_value": -128,
    "flag_values": [-1, 0, 1],
    "flag_meanings": "pass_through inactive active",
}
"""The activity flags of `mesh/idomain`, with the integer sentinel the v2 stamps on it."""

DESCENT_ARRAYS = (
    ("descent_receiver", "receiver", "int64", "Receiver cell of the descent"),
    ("descent_surface", "surface", "float64", "Filled surface of the descent"),
    ("descent_base_level", "base_level", "bool", "Seeds of the descent"),
    (
        "descent_constant_head",
        "constant_head",
        "bool",
        "Constant-head cells, where water leaves the model",
    ),
    ("descent_raised", "raised", "bool", "Cells the descent raised"),
    ("descent_channel", "channel", "bool", "Cells of the channel tree"),
    ("descent_pinned", "pinned", "bool", "Cells draining to their pin"),
)
"""The per-face descent arrays, (zarr name, Descent field, dtype, long_name)."""

_DEGREE_AXES = {
    "x": {"standard_name": "longitude", "units": "degrees_east"},
    "y": {"standard_name": "latitude", "units": "degrees_north"},
}
_METRE_AXES = {
    "x": {"standard_name": "projection_x_coordinate", "units": "m"},
    "y": {"standard_name": "projection_y_coordinate", "units": "m"},
}


def crs_attributes(crs: str | None) -> dict[str, object]:
    """The CF grid-mapping attributes of a CRS (`to_cf` plus `epsg_code`), empty without one."""
    if not crs:
        return {}
    from pyproj import CRS
    from pyproj.exceptions import CRSError

    try:
        parsed = CRS.from_user_input(crs)
    except CRSError:
        return {"crs_wkt": str(crs)}
    attrs = dict(parsed.to_cf())
    if "crs_wkt" not in attrs:
        attrs["crs_wkt"] = parsed.to_wkt()
    epsg = parsed.to_epsg()
    if epsg is not None:
        attrs["epsg_code"] = int(epsg)
    return attrs


def _grid_mapping_attrs(crs: str) -> dict[str, object]:
    """The attrs of a raster `<name>_crs` variable: exactly `to_cf`, as the v2 writes them."""
    if not crs:
        return {}
    from pyproj import CRS
    from pyproj.exceptions import CRSError

    try:
        return dict(CRS.from_user_input(crs).to_cf())
    except CRSError:
        return {}


def _root_crs_attrs(crs: str) -> dict[str, object]:
    attrs = {k: v for k, v in crs_attributes(crs).items() if k in ROOT_CRS_KEYS}
    attrs.setdefault("grid_mapping_name", "latitude_longitude")
    attrs.setdefault("crs_wkt", str(crs))
    return attrs


def _is_geographic(crs: str) -> bool:
    from pyproj import CRS
    from pyproj.exceptions import CRSError

    try:
        return bool(CRS.from_user_input(crs).is_geographic)
    except CRSError:
        return False


def _raster_fill(dtype: np.dtype, nodata: float) -> float | int | None:
    """The Zarr fill value of a raster, None when its type cannot hold the nodata."""
    if dtype.kind == "f":
        return float(nodata)
    if dtype.kind in "iu" and float(nodata).is_integer():
        limits = np.iinfo(dtype)
        if limits.min <= nodata <= limits.max:
            return int(nodata)
    return None


def _write_mesh(store: FolderStore, grid: Grid, n_layers: int) -> None:
    """The UGRID `mesh/` group of the grid, with the layer count of the model."""
    has_crs = grid.crs is not None
    arrays = ugrid(grid, crs_variable=has_crs)
    attrs = ugrid_attrs(grid, crs_variable=has_crs)
    group_attrs = attrs.pop("mesh")
    group_attrs["n_layers"] = int(n_layers)
    if has_crs:
        cf = crs_attributes(grid.crs)
        attrs["crs"] = _root_crs_attrs(grid.crs or "")
        group_attrs["crs"] = cf.get("crs_wkt", str(grid.crs))
    mesh = store.root().require_group("mesh")
    mesh.attrs.update(group_attrs)
    for name, values in arrays.items():
        store.write_array(
            f"mesh/{name}", values, MESH_DIMENSIONS.get(name, ()), attrs.get(name, {})
        )


def _array_at(store: FolderStore, path: str):
    """The stored array at `path` of fields.zarr."""
    group = store.root()
    *parents, leaf = path.split("/")
    for part in parents:
        group = group[part]
    return group[leaf]


def _write_column(store: FolderStore, model: Model) -> None:
    """What the solved column adds to the mesh: topography, interfaces, thickness, activity."""
    column = model.column
    top = np.asarray(column.top, dtype=np.float64).reshape(-1)
    botm = np.atleast_2d(np.asarray(column.botm, dtype=np.float64))
    interfaces = np.vstack([top.reshape(1, -1), botm])
    column_fields = {
        "topography": top,
        "layer_thickness": interfaces[:-1] - interfaces[1:],
        "idomain": np.atleast_2d(np.asarray(column.idomain)).astype("int8"),
    }
    for name, values in column_fields.items():
        store.write_field(name, values)
    store.write_array(
        "mesh/z_interfaces", interfaces, ("layer_interface", "face"), Z_INTERFACE_ATTRS
    )
    _array_at(store, FIELDS["idomain"].path).attrs.update(IDOMAIN_FLAGS)


def _write_descent(store: FolderStore, grid: Grid, model: Model) -> None:
    """The descent of the model under `mesh/descent_*`, and the open-water cells beside it."""
    descent = model.descent
    open_water = np.zeros(grid.n_cells, dtype=bool)
    if descent is None:
        for lake in model.lakes:
            open_water[np.asarray(lake.cells, dtype=np.int64)] = True
    else:
        open_water = np.asarray(descent.lake_of) >= 0
        diagonals = resolve_diagonal_neighbors(
            geometry(grid).padded, n_cells=grid.n_cells, requested=True
        )
        receiver_attrs: dict[str, object] = {
            "long_name": "Receiver cell of the descent",
            "adjacency": "shared_nodes" if diagonals else "shared_faces",
            "epsilon": float(descent.epsilon),
            "n_raised": int(descent.n_raised),
            "n_lake_flooded": int(descent.n_lake_flooded),
            "n_pinned_raised": int(descent.n_pinned_raised),
            "n_channel": int(np.count_nonzero(descent.channel)),
            "n_pinned": int(np.count_nonzero(descent.pinned)),
            "max_raise_m": float(descent.max_raise_m),
            "max_lake_flood_m": float(descent.max_lake_flood_m),
            "max_pinned_raise_m": float(descent.max_pinned_raise_m),
        }
        for name, field_name, dtype, long_name in DESCENT_ARRAYS:
            attrs = receiver_attrs if name == "descent_receiver" else {"long_name": long_name}
            store.write_array(
                f"mesh/{name}",
                np.asarray(getattr(descent, field_name), dtype=dtype),
                ("face",),
                attrs,
            )
        feet = np.unique(np.asarray(descent.dam_foot, dtype=np.int64))
        store.write_array(
            "mesh/descent_dam_foot",
            feet,
            ("record",),
            {"long_name": "Cells below the dams, where the stream under a lake starts"},
        )
        if descent.basin is not None:
            store.write_array(
                "mesh/descent_basin",
                np.asarray(descent.basin, dtype=bool),
                ("face",),
                {
                    "long_name": "Basin of the descent at the catchment outlet",
                    "descent_outlet": int(descent.basin_outlet),
                    "basin_rule": str(descent.basin_rule),
                    "basin_area_m2": float(descent.basin_area_m2),
                    "basin_seeded_at_outlet": bool(descent.basin_seeded_at_outlet),
                    "basin_version": BASIN_VERSION,
                },
            )
        # The v2 stores the fraction with the basin it weighs only.
        if descent.basin is not None and descent.catchment_fraction is not None:
            store.write_array(
                "mesh/catchment_fraction",
                np.asarray(descent.catchment_fraction, dtype=np.float64),
                ("face",),
                {
                    "long_name": "Share of the cell area inside the delineated catchment polygon",
                    "units": "1",
                },
            )
    store.write_array(
        "mesh/open_water",
        open_water,
        ("face",),
        {"long_name": "Cells whose surface-water extent is an input of the model"},
    )


def _write_geographic(store: FolderStore, site: Site) -> None:
    """The rasters of the geographic step under `geographic/`, each on its own x/y grid."""
    fields = geographic_fields(site)
    crs = str(getattr(site, "crs", "") or "")
    cf = _grid_mapping_attrs(crs)
    geographic = _is_geographic(crs)
    for name in STORED_RASTERS:
        raster = site.rasters.get(name)
        if raster is None:
            continue
        values = np.asarray(fields[f"geographic/{name}"])
        transform = tuple(float(v) for v in raster.transform)
        nodata = float(raster.nodata) if raster.nodata is not None else RASTER_NODATA
        north_up = len(transform) >= 6 and transform[1] == 0.0 and transform[3] == 0.0
        dims = tuple(f"{name}_dim{i}" for i in range(values.ndim))
        if values.ndim >= 2 and north_up:
            dims = (*dims[:-2], f"{name}_y", f"{name}_x")
        fill = _raster_fill(values.dtype, nodata)
        attrs: dict[str, object] = {
            "transform": list(transform),
            "crs": crs,
            "nodata": nodata,
            "shape": list(values.shape),
        }
        if fill is not None:
            attrs["missing_value"] = fill
        if values.ndim >= 2 and north_up:
            for axis in "xy":
                store.write_array(
                    f"geographic/{name}_{axis}",
                    np.asarray(fields[f"geographic/{name}_{axis}"], dtype=np.float64),
                    (f"{name}_{axis}",),
                    {
                        **(_DEGREE_AXES[axis] if geographic else _METRE_AXES[axis]),
                        "long_name": f"{axis} coordinate of the pixel centre of {name}",
                        "axis": axis.upper(),
                    },
                )
        if cf:
            store.write_array(f"geographic/{name}_crs", np.zeros((), dtype="int32"), (), cf)
            attrs["grid_mapping"] = f"{name}_crs"
        store.write_array(
            f"geographic/{name}", values, dims, attrs, fill_value=fill, compressors=[blosc()]
        )


def write_fields(store: FolderStore, site: Site, grid: Grid, model: Model) -> None:
    """Write the static fields of the run: the CRS, the mesh group, the column, the descent, the rasters."""
    n_layers = int(np.atleast_2d(np.asarray(model.column.botm)).shape[0])
    crs = getattr(site, "crs", None) or grid.crs
    if crs:
        store.write_array("crs", np.zeros((), dtype="int32"), (), _root_crs_attrs(str(crs)))
    _write_mesh(store, grid, n_layers)
    _write_column(store, model)
    _write_descent(store, grid, model)
    _write_geographic(store, site)
