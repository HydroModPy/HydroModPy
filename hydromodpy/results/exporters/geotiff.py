"""Export fields and geographic rasters of a run to GeoTIFF.

A field lives on the unstructured mesh and is rasterized; a geographic raster
(the DEM the catchment was cut from, the filled one) is a raster already and
is written as it is, or warped when a CRS or a resolution is asked.

Output rasters honor the OGC Cloud Optimized GeoTIFF (COG) 1.0 spec:
internal tiling at 512x512 and zstd compression. The COG driver builds
overviews at 2/4/8/16/32x only when the image is larger than one tile, so a
small catchment carries none. Each raster carries provenance tags so
consumers can trace back to the source simulation and the period it shows.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np

from hydromodpy.core.logging import get_logger
from hydromodpy.results.derive.virtual_fields import field_descriptor
from hydromodpy.results.exporters.fields import native_crs, one_layer, read_field_step
from hydromodpy.results.zarr_store.simulation_zarr import SimulationZarr

if TYPE_CHECKING:
    from rasterio.enums import Resampling

    from hydromodpy.results.field_registry import FieldDescriptor

logger = get_logger(__name__)

_COG_TILE = 512
_COG_ZSTD_LEVEL = 5


def export_geotiff(
    zarr_path: str | Path,
    sim_id: str,
    variable: str,
    timestep: int,
    output_path: str | Path,
    *,
    layer: int | None = None,
    resolution: float | None = None,
    native_resolution: float | None = None,
    crs: str | None = None,
    nodata: float = -9999.0,
    values: np.ndarray | None = None,
    period: str | None = None,
    model_time: str | None = None,
) -> Path:
    """Rasterize a field from the unstructured mesh into a GeoTIFF.

    The mesh is rasterized in the CRS it is stored in. When ``crs`` names
    another one, that raster is then reprojected, and ``resolution`` sizes the
    pixels of the reprojected raster, in units of ``crs``.

    Requires ``rasterio`` and ``shapely``.

    Parameters
    ----------
    zarr_path : str or Path
        Path to the simulation Zarr store.
    sim_id : str
        Simulation UUID.
    variable : str
        Field name.
    timestep : int
        Timestep index. Ignored for a static field.
    output_path : str or Path
        Destination ``.tif`` file.
    layer : int, optional
        Layer of a field of several layers. Required when the field holds
        more than one: a GeoTIFF holds one layer.
    resolution : float, optional
        Pixel size of the written raster, in units of ``crs``. Left out, the
        pixel of the rasterized mesh, carried into ``crs`` by the reprojection.
    native_resolution : float, optional
        Pixel size the mesh is rasterized at, in units of the CRS it is stored
        in, when ``resolution`` does not give it. Left out, the side of a square
        of the mean cell area.
    crs : str
        Coordinate reference system of the output. When it differs from the
        CRS the mesh is stored in, the raster is reprojected into it.
    nodata : float
        NoData value in the output raster.
    values : numpy.ndarray, optional
        The per-cell values to write, when the caller computed them. The
        store is then read for the mesh only.
    period : str, optional
        The period the values describe (``2002-10``), written in the
        ``HMP_PERIOD`` tag.
    model_time : str, optional
        The model instant the values describe (the end of their period), written in
        the ``HMP_TIMESTAMP`` tag. The wall clock of the export is ``HMP_EXPORTED_AT``.

    Returns
    -------
    Path
        The written file path.

    Raises
    ------
    ValueError
        Raised when ``crs`` is missing, when the field holds
        several layers and none is given, or when the mesh cannot be
        rasterized.
    KeyError
        Raised when ``variable`` is not stored in the Zarr hierarchy.

    Examples
    --------
    >>> export_geotiff(
    ...     run_zarr, run.sim_id, "head", -1, "head.tif", resolution=25, crs="EPSG:2154"
    ... )  # doctest: +SKIP
    """
    from rasterio.features import rasterize
    from rasterio.transform import from_bounds

    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    descriptor = field_descriptor(variable)
    if crs is None:
        raise ValueError("GeoTIFF export requires an explicit CRS.")

    sz = SimulationZarr(zarr_path)
    try:
        grp = sz.root
        mesh = grp["mesh"]
        vertices = mesh["vertices"][:]
        connectivity = mesh["face_node_connectivity"][:]
        source_crs = native_crs(grp)
        data = values if values is not None else read_field_step(sz, sim_id, variable, timestep)
    finally:
        sz.close()
    data = one_layer(data, variable, layer, "GeoTIFF")

    dtype = "float32" if np.asarray(data).dtype == np.float32 else "float64"
    # An inactive or dry cell holds NaN, which a GIS reads as a value: it is the nodata.
    data = np.where(np.isfinite(data), data, nodata)
    boxes = _rectangles(vertices[:, :2], connectivity)
    shapes = None if boxes is not None else _cell_shapes(vertices, connectivity, data)
    if shapes == []:
        raise ValueError("No valid polygons to rasterize")
    # A resolution in units of another CRS cannot size the pixels of the mesh CRS.
    reprojected = source_crs is not None and not _same_crs(crs, source_crs)
    pixel = native_resolution if reprojected or resolution is None else resolution
    if pixel is None:
        if boxes is not None:
            x0, x1, y0, y1 = boxes
            pixel = float(np.sqrt(np.mean((x1 - x0) * (y1 - y0))))
        else:
            pixel = float(np.sqrt(np.mean([poly.area for poly, _ in shapes])))

    xmin = float(vertices[:, 0].min())
    ymin = float(vertices[:, 1].min())
    xmax = float(vertices[:, 0].max())
    ymax = float(vertices[:, 1].max())

    width = max(1, int(np.ceil((xmax - xmin) / pixel)))
    height = max(1, int(np.ceil((ymax - ymin) / pixel)))
    transform = from_bounds(xmin, ymin, xmax, ymax, width, height)

    cells = None if boxes is None else _pixel_of_cells(boxes, transform, (height, width))
    if cells is not None:
        # Each pixel centre lies inside one cell: the burn of the polygons, without them.
        raster = np.full((height, width), nodata, dtype=dtype)
        raster[cells] = data
    else:
        if shapes is None:
            shapes = _cell_shapes(vertices, connectivity, data)
        raster = rasterize(
            shapes,
            out_shape=(height, width),
            transform=transform,
            fill=nodata,
            dtype=dtype,
        )

    if source_crs is None:
        # No grid mapping in the store: the caller's CRS is the only statement
        # about where these coordinates are, so tag with it and warp nothing.
        logger.warning(
            "No CRS recorded in the run store: tagging %s as %s without reprojecting.",
            output_path.name,
            crs,
        )
    else:
        raster, transform = _warp(
            raster,
            transform,
            source_crs,
            crs,
            nodata=nodata,
            resampling=_resampling_for(descriptor, data),
            resolution=resolution if reprojected else None,
        )

    tags = {
        "HMP_SIM_ID": str(sim_id),
        "HMP_VARIABLE": str(variable),
        "HMP_UNITS": descriptor.units,
        "HMP_EXPORTED_AT": datetime.now(UTC).isoformat(),
    }
    if model_time:
        tags["HMP_TIMESTAMP"] = str(model_time)
    if period:
        tags["HMP_PERIOD"] = period
    _write_cog(output_path, raster, transform=transform, crs=crs, nodata=nodata, tags=tags)
    logger.info("Exported COG GeoTIFF: %s (%dx%d)", output_path, raster.shape[1], raster.shape[0])
    return output_path


def export_geographic_raster(
    zarr_path: str | Path,
    sim_id: str,
    name: str,
    output_path: str | Path,
    *,
    crs: str | None = None,
    resolution: float | None = None,
) -> Path:
    """Write one geographic raster of a run (``watershed_dem``...) to a GeoTIFF.

    The raster is written on its own grid. ``crs`` reprojects it and
    ``resolution`` resamples it, bilinearly: a DEM is continuous. The nodata
    value is the one the raster was stored with.

    Raises
    ------
    KeyError
        The run stores no raster of that name.
    """
    from rasterio.transform import Affine

    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    sz = SimulationZarr(zarr_path)
    try:
        data, meta = sz.read_geographic_raster(name)
    finally:
        sz.close()
    raster = np.asarray(data)
    if raster.dtype != np.float32:
        raster = raster.astype("float64")
    if raster.ndim == 3:
        raster = raster[0]
    transform = Affine(*tuple(meta["transform"])[:6])
    source_crs = str(meta.get("crs") or "") or None
    nodata = float(meta.get("nodata", -99999.0))
    target_crs = crs or source_crs
    if target_crs is None:
        raise ValueError(f"Geographic raster {name!r} carries no CRS; give crs to tag it.")
    if source_crs is not None and (crs is not None or resolution is not None):
        from rasterio.enums import Resampling

        raster, transform = _warp(
            raster,
            transform,
            source_crs,
            target_crs,
            nodata=nodata,
            resampling=Resampling.bilinear,
            resolution=resolution,
        )
    tags = {
        "HMP_SIM_ID": str(sim_id),
        "HMP_VARIABLE": str(name),
        "HMP_EXPORTED_AT": datetime.now(UTC).isoformat(),
    }
    _write_cog(output_path, raster, transform=transform, crs=target_crs, nodata=nodata, tags=tags)
    logger.info("Exported COG GeoTIFF: %s (%dx%d)", output_path, raster.shape[1], raster.shape[0])
    return output_path


def _cell_shapes(
    vertices: np.ndarray, connectivity: np.ndarray, data: np.ndarray
) -> list[tuple[Any, float]]:
    """Return the valid polygon of each cell with its value, in cell order."""
    from shapely.geometry import Polygon

    shapes = []
    for i, face in enumerate(connectivity):
        node_ids = face[face >= 0]
        coords = vertices[node_ids, :2]
        if len(coords) < 3:
            continue
        poly = Polygon(coords)
        if poly.is_valid and not poly.is_empty:
            shapes.append((poly, float(data[i])))
    return shapes


def _rectangles(
    vertices: np.ndarray, connectivity: np.ndarray
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray] | None:
    """Return the x and y bounds of each cell when every cell is an axis-aligned rectangle.

    A cell qualifies when it has four nodes, in ring order, on the four corners
    of its bounding box. Anything else returns None.
    """
    if connectivity.ndim != 2 or connectivity.shape[0] == 0 or connectivity.shape[1] < 4:
        return None
    if (connectivity[:, 4:] >= 0).any() or (connectivity[:, :4] < 0).any():
        return None
    corners = vertices[connectivity[:, :4]]
    x, y = corners[..., 0], corners[..., 1]
    x0, x1 = x.min(axis=1), x.max(axis=1)
    y0, y1 = y.min(axis=1), y.max(axis=1)
    if not ((x1 > x0) & (y1 > y0)).all():
        return None
    on_x0, on_x1 = x == x0[:, None], x == x1[:, None]
    on_y0, on_y1 = y == y0[:, None], y == y1[:, None]
    if not ((on_x0 | on_x1) & (on_y0 | on_y1)).all():
        return None
    code = on_x1.astype(np.int8) * 2 + on_y1.astype(np.int8)
    if not (np.sort(code, axis=1) == np.arange(4)).all():
        return None
    # A ring walks the box edge by edge: two consecutive corners differ in one coordinate.
    step = code ^ np.roll(code, -1, axis=1)
    if not ((step == 1) | (step == 2)).all():
        return None
    return x0, x1, y0, y1


def _pixel_of_cells(
    boxes: tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray],
    transform: Any,
    shape: tuple[int, int],
) -> tuple[np.ndarray, np.ndarray] | None:
    """Return the row and column of each cell when the cells are the pixels of ``transform``.

    Every cell must span one pixel, sit on the pixel lattice and own its pixel
    alone. Then the pixel centre lies inside its cell only, as the polygon burn
    reads it. Anything else returns None.
    """
    x0, x1, y0, y1 = boxes
    px, py = transform.a, -transform.e
    tol = 1e-6 * min(px, py)
    if not (np.abs((x1 - x0) - px) <= tol).all() or not (np.abs((y1 - y0) - py) <= tol).all():
        return None
    cols = np.rint((x0 - transform.c) / px).astype(np.int64)
    rows = np.rint((transform.f - y1) / py).astype(np.int64)
    if not (np.abs(x0 - (transform.c + cols * px)) <= tol).all():
        return None
    if not (np.abs(y1 - (transform.f - rows * py)) <= tol).all():
        return None
    height, width = shape
    if cols.min() < 0 or rows.min() < 0 or cols.max() >= width or rows.max() >= height:
        return None
    flat = rows * width + cols
    if np.bincount(flat, minlength=height * width).max() > 1:
        return None
    return rows, cols


def _same_crs(one: str, other: str) -> bool:
    """Return whether two CRS strings name the same reference system."""
    from rasterio.crs import CRS

    return CRS.from_user_input(one) == CRS.from_user_input(other)


def _warp(
    raster: np.ndarray,
    transform: Any,
    source_crs: str,
    target_crs: str,
    *,
    nodata: float,
    resampling: Resampling,
    resolution: float | None = None,
) -> tuple[np.ndarray, Any]:
    """Reproject or resample a raster; return it unchanged when nothing changes."""
    from rasterio.transform import array_bounds
    from rasterio.warp import calculate_default_transform, reproject

    if _same_crs(target_crs, source_crs) and resolution is None:
        return raster, transform
    height, width = raster.shape
    west, south, east, north = array_bounds(height, width, transform)
    dst_transform, dst_width, dst_height = calculate_default_transform(
        source_crs,
        target_crs,
        width,
        height,
        left=west,
        bottom=south,
        right=east,
        top=north,
        resolution=resolution,
    )
    destination = np.full((dst_height, dst_width), nodata, dtype=raster.dtype)
    reproject(
        source=raster,
        destination=destination,
        src_transform=transform,
        src_crs=source_crs,
        src_nodata=nodata,
        dst_transform=dst_transform,
        dst_crs=target_crs,
        dst_nodata=nodata,
        resampling=resampling,
    )
    return destination, dst_transform


def _write_cog(
    output_path: Path,
    raster: np.ndarray,
    *,
    transform: Any,
    crs: str,
    nodata: float,
    tags: dict[str, str],
) -> None:
    """Write one band as a Cloud Optimized GeoTIFF.

    A plain tiled GTiff is written in memory, then the GDAL COG driver
    (>=3.1) produces the final file in one CreateCopy pass. The COG driver
    lays out tiles, overviews and IFDs in the order the spec requires;
    building overviews after a plain GTiff write does not yield a valid COG.
    """
    import rasterio
    import rasterio.shutil
    from rasterio.io import MemoryFile

    height, width = raster.shape
    with MemoryFile() as memfile:
        with memfile.open(
            driver="GTiff",
            height=height,
            width=width,
            count=1,
            dtype=raster.dtype.name,
            crs=crs,
            transform=transform,
            nodata=nodata,
        ) as tmp:
            tmp.write(raster, 1)
            tmp.update_tags(**tags)
        rasterio.shutil.copy(
            memfile.name,
            str(output_path),
            driver="COG",
            compress="ZSTD",
            level=_COG_ZSTD_LEVEL,
            predictor="YES",
            blocksize=_COG_TILE,
            overview_resampling="AVERAGE",
        )


def _resampling_for(descriptor: FieldDescriptor, values: np.ndarray) -> Resampling:
    """Pick the warp resampling rule for one field.

    The registry carries no categorical flag, so the values decide: a
    dimensionless field made of whole numbers is a mask or a class code
    (``seepage_mask`` is 0/1) and interpolating it would invent classes the
    model never produced, so it takes nearest. Anything else is continuous
    (head in m, a fractional dimensionless field such as porosity) and takes
    bilinear. Unreadable values fall back to nearest, the conservative rule:
    it can only ever repeat a value that is already in the source raster.
    """
    from rasterio.enums import Resampling

    finite = values[np.isfinite(values)]
    if finite.size == 0:
        return Resampling.nearest
    integral = bool(np.all(finite == np.rint(finite)))
    if descriptor.units == "1" and integral:
        return Resampling.nearest
    return Resampling.bilinear
