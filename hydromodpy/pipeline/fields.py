"""Static fields written beside the solved time series in the flat root of `fields.zarr`.

The store follows CF-1.11, ACDD-1.3, and UGRID-1.0 so xugrid, xarray, and QGIS open the
root group directly:

- `crs` sits at the root with the full CF grid-mapping dictionary, WKT, and `epsg_code`;
- UGRID 2D topology (`mesh`, `node_x`, `node_y`, `face_x`, `face_y`, anticlockwise
  `face_node_connectivity`, `edge_node_connectivity`, `edge_face_connectivity`) sits at
  the root;
- column, area, drainage, catchment, streambed, and descent fields sit at their `FIELDS`
  names at the root (`ground_altitude`, `layer_top`, `layer_bottom`, `cell_activity`,
  `cell_area`, `catchment_fraction`, `drain_altitude`, `descent_receiver`);
- terrain rasters sit under `terrain/<name>/` (`values`, `x`, `y`, `crs`) on their native
  pixel grids so no resampling loses resolution.
"""

from __future__ import annotations

import numpy as np

from hydromodpy.budget import mean_rate
from hydromodpy.grid import Grid, geometry
from hydromodpy.mesh.layout import DIMENSIONS as MESH_DIMENSIONS
from hydromodpy.mesh.layout import ugrid, ugrid_attrs
from hydromodpy.model import Model
from hydromodpy.model.boundaries import Drain
from hydromodpy.runs.zarr_store import FolderStore, blosc
from hydromodpy.store import FORMAT
from hydromodpy.terrain.delineate import STORED_RASTERS, geographic_fields
from hydromodpy.terrain.dem import Site
from hydromodpy.terrain.routing import resolve_diagonal_neighbors
from hydromodpy.time import lengths

# %% constants
RASTER_NODATA = -9999.0
"""No-data value of a terrain raster that declares none."""

CELL_ACTIVITY_FLAGS: dict[str, object] = {
    "missing_value": -128,
    "flag_values": [-1, 0, 1],
    "flag_meanings": "pass_through inactive active",
}
"""Activity flag metadata of `cell_activity`: 1 active, 0 inactive, -1 pass-through."""

_DEGREE_AXES = {
    "x": {"standard_name": "longitude", "units": "degrees_east"},
    "y": {"standard_name": "latitude", "units": "degrees_north"},
}
_METRE_AXES = {
    "x": {"standard_name": "projection_x_coordinate", "units": "m"},
    "y": {"standard_name": "projection_y_coordinate", "units": "m"},
}


# %% CRS and faces
def crs_attributes(crs: str | None) -> dict[str, object]:
    """Full CF grid-mapping attributes of a CRS, with `crs_wkt` and `epsg_code` when known.

    Parameters
    ----------
    crs : str | None
        CRS in a form pyproj reads, None or "" for none. Set in `pipeline.fields._write_terrain` or
        `pipeline.fields.write_fields`.

    Returns
    -------
    dict[str, object]
        CF grid-mapping attributes, empty without a CRS, `crs_wkt` alone when it cannot be parsed.
    """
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


def _is_geographic(crs: str) -> bool:
    """Whether `crs` is geographic (degrees) rather than projected (metres).

    Parameters
    ----------
    crs : str
        CRS in a form pyproj reads. Set in `pipeline.fields._write_terrain`.

    Returns
    -------
    bool
        True for a geographic CRS, False when it cannot be parsed.
    """
    from pyproj import CRS
    from pyproj.exceptions import CRSError

    try:
        return bool(CRS.from_user_input(crs).is_geographic)
    except CRSError:
        return False


def _geospatial_bounds(grid: Grid, crs: str | None) -> dict[str, object]:
    """ACDD-1.3 geospatial bounding attributes from the mesh nodes.

    Parameters
    ----------
    grid : Grid
        Grid whose vertices give the box. From `Prepared.model`.
    crs : str | None
        CRS of the vertices, None when unknown. Set in `pipeline.fields.write_fields`.

    Returns
    -------
    dict[str, object]
        ACDD attributes of the box, in the CRS and in longitude and latitude.
    """
    xy = np.asarray(grid.vertices, dtype=np.float64)[:, :2]
    if xy.size == 0:
        return {}
    xmin, ymin = float(xy[:, 0].min()), float(xy[:, 1].min())
    xmax, ymax = float(xy[:, 0].max()), float(xy[:, 1].max())
    bounds: dict[str, object] = {
        "geospatial_x_min": xmin,
        "geospatial_x_max": xmax,
        "geospatial_y_min": ymin,
        "geospatial_y_max": ymax,
    }
    if not crs:
        return bounds
    from pyproj import CRS, Transformer
    from pyproj.exceptions import CRSError

    try:
        src = CRS.from_user_input(crs)
        tx = Transformer.from_crs(src, CRS.from_epsg(4326), always_xy=True)
        corners_x = [xmin, xmax, xmax, xmin]
        corners_y = [ymin, ymin, ymax, ymax]
        lons, lats = tx.transform(corners_x, corners_y)
        if np.all(np.isfinite(lons)) and np.all(np.isfinite(lats)):
            bounds |= {
                "geospatial_lon_min": float(min(lons)),
                "geospatial_lon_max": float(max(lons)),
                "geospatial_lat_min": float(min(lats)),
                "geospatial_lat_max": float(max(lats)),
            }
    except CRSError:
        pass
    return bounds


def anticlockwise_faces(vertices: np.ndarray, cells: np.ndarray) -> np.ndarray:
    """Orient every face vertex ring anticlockwise (positive shoelace area) in place of order.

    Face indices do not move; only the node order of clockwise polygons is reversed, keeping
    trailing -1 padding at the end of each row.

    Parameters
    ----------
    vertices : np.ndarray
        Node coordinates, (n_nodes, 2). From `Grid.vertices`.
    cells : np.ndarray
        Node indices of each cell, -1 padded at the end of each row. From `mesh.layout.ugrid`.

    Returns
    -------
    np.ndarray
        Copy of `cells` with every ring anticlockwise, int32.
    """
    xy = np.asarray(vertices, dtype=np.float64)[:, :2]
    out = np.array(cells, dtype=np.int32, copy=True)
    if out.ndim != 2 or out.shape[0] == 0 or out.shape[1] < 3:
        return out
    counts = (out >= 0).sum(axis=1)
    cols = np.arange(out.shape[1])[None, :]
    valid = cols < counts[:, None]
    nxt = np.where(cols + 1 < counts[:, None], cols + 1, 0)
    rows = np.arange(out.shape[0])[:, None]
    origin = xy[np.where(counts > 0, out[:, 0], 0)]
    p = np.where(valid[..., None], xy[np.where(valid, out, 0)], 0.0) - origin[:, None]
    q = np.where(valid[..., None], xy[np.where(valid, out[rows, nxt], 0)], 0.0) - origin[:, None]
    signed_double = np.where(valid, p[..., 0] * q[..., 1] - q[..., 0] * p[..., 1], 0.0).sum(axis=1)
    for i in np.flatnonzero(signed_double < 0.0):
        k = int(counts[i])
        out[i, :k] = out[i, k - 1 :: -1]
    return out


# %% writing each group of fields
def _raster_fill(dtype: np.dtype, nodata: float) -> float | int | None:
    """The Zarr fill value of a raster, None when its type cannot hold the nodata.

    Parameters
    ----------
    dtype : np.dtype
        Data type of the raster. From `terrain.delineate.geographic_fields`.
    nodata : float
        No-data value of the raster. Set in `pipeline.fields._write_terrain`.

    Returns
    -------
    float | int | None
        Fill value for Zarr, None when the type cannot hold the no-data value.
    """
    if dtype.kind == "f":
        return float(nodata)
    if dtype.kind in "iu" and float(nodata).is_integer():
        limits = np.iinfo(dtype)
        if limits.min <= nodata <= limits.max:
            return int(nodata)
    return None


def _write_mesh(store: FolderStore, grid: Grid, crs: str | None) -> None:
    """Write flat root UGRID-1.0 topology with anticlockwise faces and mesh metadata.

    Parameters
    ----------
    store : FolderStore
        Run store to write in. Set in `pipeline.record.record`.
    grid : Grid
        Grid of the run. From `Prepared.model`.
    crs : str | None
        CRS of the grid, None when unknown. Set in `pipeline.fields.write_fields`.
    """
    has_crs = bool(crs)
    arrays = ugrid(grid, crs_variable=False)
    attrs = ugrid_attrs(grid, crs_variable=has_crs)
    group_attrs = attrs.pop("mesh")
    root = store.root()
    root_meta: dict[str, object] = {
        "mesh_engine": group_attrs["engine"],
        "start_index": 0,
        "n_nodes": int(group_attrs["n_nodes"]),
        **_geospatial_bounds(grid, crs),
    }
    if "engine_seed" in group_attrs:
        root_meta["engine_seed"] = int(group_attrs["engine_seed"])
    if "structured_shape" in group_attrs:
        root_meta["structured_shape"] = group_attrs["structured_shape"]
    root.attrs.update(root_meta)

    arrays["face_node_connectivity"] = anticlockwise_faces(
        grid.vertices, arrays["face_node_connectivity"]
    )
    arrays.pop("vertices", None)  # node_x and node_y carry the UGRID node coordinates
    topology = arrays.pop("topology")
    topology_attrs = attrs.pop("topology")
    store.write_array("mesh", topology, (), topology_attrs)
    for name, values in arrays.items():
        item_attrs = dict(attrs.get(name, {}))
        dims = MESH_DIMENSIONS.get(name, ())
        if name in ("face_family", "face_zone"):
            item_attrs |= {"mesh": "mesh", "location": "face", "units": "1"}
            if has_crs:
                item_attrs["grid_mapping"] = "crs"
        elif name == "edge_family":
            item_attrs |= {"mesh": "mesh", "location": "edge", "units": "1"}
        store.write_array(name, values, dims, item_attrs)


def _write_column(store: FolderStore, grid: Grid, model: Model) -> None:
    """Write cell areas, ground altitude, layer bounds, activity, drains, and streambeds.

    Parameters
    ----------
    store : FolderStore
        Run store to write in. Set in `pipeline.record.record`.
    grid : Grid
        Grid of the run. From `Prepared.model`.
    model : Model
        Model of the run. From `Prepared.model`.
    """
    column = model.column
    top = np.asarray(column.top, dtype=np.float64).reshape(-1)
    botm = np.atleast_2d(np.asarray(column.botm, dtype=np.float64))
    layer_top = np.vstack([top.reshape(1, -1), botm[:-1]])
    store.write_field("cell_area", np.asarray(grid.area, dtype=np.float64))
    store.write_field("ground_altitude", top)
    store.write_field("layer_top", layer_top)
    store.write_field("layer_bottom", botm)
    store.write_field("cell_activity", np.atleast_2d(np.asarray(column.idomain)).astype("int8"))
    store.root()["cell_activity"].attrs.update(CELL_ACTIVITY_FLAGS)

    drains = [b for b in model.boundaries if isinstance(b, Drain)]
    if drains:
        altitude = np.full(grid.n_cells, np.nan, dtype=np.float64)
        for drain in drains:
            altitude[np.asarray(drain.cells, dtype=np.int64)] = np.asarray(
                drain.elevation, dtype=np.float64
            )
        store.write_field("drain_altitude", altitude)

    if model.rivers:
        bed_top = np.full(grid.n_cells, np.nan, dtype=np.float64)
        disconn = np.full(grid.n_cells, np.nan, dtype=np.float64)
        for river in model.rivers:
            cells = np.asarray(river.cell, dtype=np.int64)
            valid = cells >= 0
            bed_top[cells[valid]] = np.asarray(river.rtp, dtype=np.float64)[valid]
            disconn[cells[valid]] = (
                np.asarray(river.rtp, dtype=np.float64)[valid]
                - np.asarray(river.rbth, dtype=np.float64)[valid]
            )
        store.write_field("streambed_altitude", bed_top)
        store.write_field("streambed_disconnection_head", disconn)


def _write_mean_recharge(store: FolderStore, grid: Grid, model: Model, water: np.ndarray) -> None:
    """The mean recharge the solver is given, on the active cells out of the water, m/s.

    It scales the threshold of a stream. The budget holds less where a dry cell took none.

    Parameters
    ----------
    store : FolderStore
        Run store to write in. Set in `pipeline.record.record`.
    grid : Grid
        Grid of the run. From `Prepared.model`.
    model : Model
        Model of the run. From `Prepared.model`.
    water : np.ndarray
        True on the cells of open water. Set in `pipeline.fields._write_descent`.
    """
    if model.recharge is None:
        return
    active = (np.atleast_2d(np.asarray(model.column.idomain)) > 0).any(axis=0)
    mean = mean_rate(model.recharge, grid.area, lengths(model.time), active & ~water)
    if np.isfinite(mean):
        store.root().attrs["mean_recharge_m_s"] = mean


def _write_descent(store: FolderStore, grid: Grid, model: Model, has_crs: bool) -> None:
    """Write `catchment_fraction`, `descent_receiver` with outlet face, and descent masks.

    Parameters
    ----------
    store : FolderStore
        Run store to write in. Set in `pipeline.record.record`.
    grid : Grid
        Grid of the run. From `Prepared.model`.
    model : Model
        Model of the run. From `Prepared.model`.
    has_crs : bool
        True when the root holds a `crs` variable. Set in `pipeline.fields.write_fields`.
    """
    descent = model.descent
    face_meta: dict[str, object] = {"mesh": "mesh", "location": "face"}
    if has_crs:
        face_meta["grid_mapping"] = "crs"
    open_water = np.zeros(grid.n_cells, dtype=bool)
    if descent is None:
        for lake in model.lakes:
            open_water[np.asarray(lake.cells, dtype=np.int64)] = True
        active = (np.atleast_2d(np.asarray(model.column.idomain)) > 0).any(axis=0)
        store.write_field("catchment_fraction", active.astype(np.float64))
    else:
        open_water = np.asarray(descent.lake_of) >= 0
        diagonals = resolve_diagonal_neighbors(
            geometry(grid).padded, n_cells=grid.n_cells, requested=True
        )
        store.write_field("descent_receiver", np.asarray(descent.receiver, dtype=np.int64))
        receiver_attrs: dict[str, object] = {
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
        if descent.basin_outlet is not None:
            receiver_attrs["outlet_face"] = int(descent.basin_outlet)
        store.root()["descent_receiver"].attrs.update(receiver_attrs)

        descent_arrays = {
            "descent_surface": (
                descent.surface,
                "float64",
                {"long_name": "Filled surface altitude of the descent", "units": "m"},
            ),
            "descent_base_level": (
                descent.base_level,
                "bool",
                {
                    "long_name": "Seeds of the descent: domain rim and constant-head cells",
                    "units": "1",
                },
            ),
            "descent_constant_head": (
                descent.constant_head,
                "bool",
                {"long_name": "Constant-head cells where water leaves the model", "units": "1"},
            ),
            "descent_raised": (
                descent.raised,
                "bool",
                {"long_name": "Cells raised by depression filling", "units": "1"},
            ),
            "descent_channel": (
                descent.channel,
                "bool",
                {"long_name": "Cells belonging to the channel tree", "units": "1"},
            ),
            "descent_pinned": (
                descent.pinned,
                "bool",
                {"long_name": "Cells draining to their pinned channel", "units": "1"},
            ),
        }
        for name, (values, dtype, attrs) in descent_arrays.items():
            store.write_array(name, np.asarray(values, dtype=dtype), ("face",), attrs | face_meta)
        feet = np.unique(np.asarray(descent.dam_foot, dtype=np.int64))
        store.write_array(
            "descent_dam_foot",
            feet,
            ("record",),
            {"long_name": "Cells below dams where the stream under a lake starts", "units": "1"},
        )
        if descent.basin is not None:
            store.write_array(
                "descent_basin",
                np.asarray(descent.basin, dtype=bool),
                ("face",),
                {
                    "long_name": "Basin of the descent draining to the catchment outlet",
                    "units": "1",
                    "descent_outlet": int(descent.basin_outlet),
                    "basin_rule": str(descent.basin_rule),
                    "basin_area_m2": float(descent.basin_area_m2),
                    "basin_seeded_at_outlet": int(bool(descent.basin_seeded_at_outlet)),
                    "basin_version": FORMAT,
                    **face_meta,
                },
            )
        if descent.catchment_fraction is not None:
            fraction = np.asarray(descent.catchment_fraction, dtype=np.float64)
        elif descent.basin is not None:
            fraction = np.asarray(descent.basin, dtype=np.float64)
        else:
            fraction = (
                (np.atleast_2d(np.asarray(model.column.idomain)) > 0).any(axis=0).astype(np.float64)
            )
        store.write_field("catchment_fraction", fraction)

    _write_mean_recharge(store, grid, model, open_water)
    store.write_array(
        "open_water",
        open_water,
        ("face",),
        {
            "long_name": "Cells whose surface-water extent is an input of the model",
            "units": "1",
            **face_meta,
        },
    )


def _write_terrain(store: FolderStore, site: Site) -> None:
    """Write terrain rasters under `terrain/<name>/` (`values`, `x`, `y`, `crs`).

    Parameters
    ----------
    store : FolderStore
        Run store to write in. Set in `pipeline.record.record`.
    site : Site
        Site whose rasters are written. From `Prepared.site`.
    """
    fields = geographic_fields(site)
    crs = site.crs or ""
    cf = crs_attributes(crs)
    geographic = _is_geographic(crs)
    for name in STORED_RASTERS:
        raster = site.rasters.get(name)
        if raster is None:
            continue
        values = np.asarray(fields[f"geographic/{name}"])
        transform = tuple(float(v) for v in raster.transform)
        nodata = float(raster.nodata) if raster.nodata is not None else RASTER_NODATA
        north_up = len(transform) >= 6 and transform[1] == 0.0 and transform[3] == 0.0
        dims = tuple(f"dim{i}" for i in range(values.ndim))
        if values.ndim >= 2 and north_up:
            dims = (*dims[:-2], "y", "x")
        fill = _raster_fill(values.dtype, nodata)
        attrs: dict[str, object] = {
            "long_name": f"Terrain raster {name}",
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
                    f"terrain/{name}/{axis}",
                    np.asarray(fields[f"geographic/{name}_{axis}"], dtype=np.float64),
                    (axis,),
                    {
                        **(_DEGREE_AXES[axis] if geographic else _METRE_AXES[axis]),
                        "long_name": f"{axis} coordinate of pixel centre of {name}",
                        "axis": axis.upper(),
                    },
                )
        if cf:
            store.write_array(f"terrain/{name}/crs", np.zeros((), dtype="int32"), (), cf)
            attrs["grid_mapping"] = "crs"
        store.write_array(
            f"terrain/{name}/values",
            values,
            dims,
            attrs,
            fill_value=fill,
            compressors=[blosc(store.storage.compression_level)],
        )


# %% every static field
def write_fields(store: FolderStore, site: Site, grid: Grid | None, model: Model | None) -> None:
    """Write static fields of the run: `crs`, flat UGRID mesh, column, descent, terrain rasters.

    Parameters
    ----------
    store : FolderStore
        Run store to write in. Set in `pipeline.record.record`.
    site : Site
        Site of the run. From `Prepared.site`.
    grid : Grid
        Grid of the run. From `Prepared.model`.
    model : Model
        Model of the run. From `Prepared.model`.
    """
    crs = site.crs or (None if grid is None else grid.crs)
    if crs:
        store.write_array("crs", np.zeros((), dtype="int32"), (), crs_attributes(str(crs)))
    if grid is not None:
        _write_mesh(store, grid, str(crs) if crs else None)
    if model is not None:
        _write_column(store, grid, model)
        _write_descent(store, grid, model, bool(crs))
    _write_terrain(store, site)
