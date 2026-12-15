"""Build geographic raster artifacts on the canonical watershed support."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import geopandas as gpd
import numpy as np
import rasterio
from rasterio.features import geometry_mask
from rasterio.windows import Window
from rasterio.windows import transform as window_transform

from hydromodpy.catchment.algorithms.geographic_paths import GeographicPaths
from hydromodpy.catchment.delineation import (
    backend_has_callables,
    resolve_delineation_backend,
)
from hydromodpy.core.fields.nodata import valid_cells
from hydromodpy.core.io.crs import ensure_crs
from hydromodpy.core.io.raster_io import write_band

DEM_NODATA = -9999.0
"""Nodata of the DEM cuts."""


@dataclass(frozen=True)
class DomainRasterProducts:
    """Raster bundle produced on the watershed support.

    The fields are file paths for the box-buffer, watershed-buffer, and
    watershed-only DEM, corrected DEM, D8 direction raster, and watershed
    contour raster. Names intentionally match the established artifacts consumed
    by solver and post-processing code.
    """

    watershed_box_buff_dem: str
    watershed_box_buff_fill: str
    watershed_box_buff_direc: str
    watershed_buff_dem: str
    watershed_buff_fill: str
    watershed_buff_direc: str
    watershed_dem: str
    watershed_fill: str
    watershed_direc: str
    watershed_contour_tif: str


def _window(
    bounds: tuple[float, float, float, float], transform: Any, shape: tuple[int, int]
) -> Window:
    """Rows and columns of the cells whose centre lies in *bounds*, inside the raster.

    The cut stays on the grid of the raster, so a polygon whose box does not fall
    on pixel edges moves no cell, and a box past the raster keeps its last row and
    column. A box on pixel edges, inside the raster, gives the cells it covers.
    """
    if transform.b != 0.0 or transform.d != 0.0 or transform.e >= 0.0:
        raise ValueError("domain rasters must be north-up, without rotation")
    xmin, ymin, xmax, ymax = bounds
    width, height = transform.a, -transform.e
    col0 = max(int(np.ceil((xmin - transform.c) / width - 0.5)), 0)
    col1 = min(int(np.floor((xmax - transform.c) / width - 0.5)), shape[1] - 1)
    row0 = max(int(np.ceil((transform.f - ymax) / height - 0.5)), 0)
    row1 = min(int(np.floor((transform.f - ymin) / height - 0.5)), shape[0] - 1)
    if col1 < col0 or row1 < row0:
        raise ValueError(f"the polygon box {bounds} holds no cell centre of the raster")
    return Window(col0, row0, col1 - col0 + 1, row1 - row0 + 1)


def _cut(
    src_path: str | Path,
    dst: str | Path,
    *,
    window_of: Any,
    inside: Any,
    nodata: float | None,
    crs_project: str | None,
) -> None:
    """Write the cells of *src_path* in the box of *window_of*, those outside *inside* as nodata.

    The output keeps the dtype of the source. Its nodata is *nodata* when given,
    the nodata of the source otherwise, and a source nodata cell takes it too.
    """
    with rasterio.open(str(src_path)) as src:
        window = _window(window_of.bounds, src.transform, src.shape)
        values = src.read(1, window=window)
        profile = src.profile.copy()
        source_nodata = src.nodata
    transform = window_transform(window, profile["transform"])
    out_nodata = nodata if nodata is not None else source_nodata
    if out_nodata is None:
        out_nodata = DEM_NODATA
    keep = geometry_mask([inside], out_shape=values.shape, transform=transform, invert=True)
    keep &= valid_cells(values, source_nodata)
    cut = np.where(keep, values, out_nodata).astype(values.dtype)
    profile.update(transform=transform, width=values.shape[1], height=values.shape[0])
    write_band(dst, cut, profile, crs=crs_project, nodata=out_nodata)


def _polygon(path: str | Path) -> Any:
    """The union of every geometry of a polygon file."""
    return gpd.read_file(str(path)).geometry.union_all()


def _cut_to_the_polygons(
    *,
    dem_path: str | Path,
    correc_path: str | Path,
    direc_path: str | Path,
    watershed_shp: str | Path,
    watershed_buff_shp: str | Path,
    paths: GeographicPaths,
    crs_project: str | None,
) -> None:
    """Cut the regional rasters down to the box, the buffered watershed and the watershed.

    A Whitebox clip set the grid on the box of the polygon. A polygon whose box
    was not on pixel edges, such as a contour drawn on another grid, put the
    domain on a grid up to half a cell off the DEM, and a box past the DEM lost
    its last row and column. The cut keeps the grid of the source. The DEM of the buffer and of
    the watershed keep the grid of the box, the fill and the D8 pointer the box
    of their own polygon, as the clips did.
    """
    box = _polygon(paths.box_buff)
    buffered = _polygon(watershed_buff_shp)
    watershed = _polygon(watershed_shp)
    _cut(
        dem_path,
        paths.watershed_box_buff_dem,
        window_of=box,
        inside=box,
        nodata=DEM_NODATA,
        crs_project=crs_project,
    )
    for polygon, dst in ((buffered, paths.watershed_buff_dem), (watershed, paths.watershed_dem)):
        _cut(
            paths.watershed_box_buff_dem,
            dst,
            window_of=box,
            inside=polygon,
            nodata=DEM_NODATA,
            crs_project=crs_project,
        )
    for src_path, names in (
        (correc_path, ("watershed_box_buff_fill", "watershed_buff_fill", "watershed_fill")),
        (direc_path, ("watershed_box_buff_direc", "watershed_buff_direc", "watershed_direc")),
    ):
        for polygon, name in zip((box, buffered, watershed), names, strict=True):
            _cut(
                src_path,
                getattr(paths, name),
                window_of=polygon,
                inside=polygon,
                nodata=None,
                crs_project=crs_project,
            )


def _write_contour(tool: Any, *, watershed_shp: str | Path, paths: GeographicPaths) -> None:
    """Draw the watershed outline on the grid of ``watershed_dem``."""
    if backend_has_callables(tool, "raster", "vector_lines_to_raster"):
        tool.raster.vector_lines_to_raster(
            str(watershed_shp),
            str(paths.watershed_contour_tif),
            base=str(paths.watershed_dem),
        )
        return
    tool.raster.write_raster(
        tool.raster.vector_lines_to_raster_vector(
            tool.raster.read_vector(str(watershed_shp)),
            base_raster=tool.raster.read_raster(str(paths.watershed_dem)),
        ),
        str(paths.watershed_contour_tif),
    )


def _mask_with_the_footprint(
    tool: Any,
    *,
    dem_path: str | Path,
    correc_path: str | Path,
    direc_path: str | Path,
    watershed_shp: str | Path,
    paths: GeographicPaths,
    crs_project: str | None,
) -> None:
    """Cut the rasters of a domain that is the extent of the DEM, by one mask.

    With ``kind = "dem"`` or ``kind = "bbox"``, the box is the bounds of the DEM
    and the watershed is the footprint of its valid cells, drawn on pixel edges.
    A cell centre lies inside that footprint exactly when the cell holds a
    value, so one rasterised mask on the grid of the DEM keeps the cells a
    polygon clip keeps. A polygon clip tests every cell against every vertex,
    and on a 40 km rectangle with holes it took 25 s per raster.
    """
    with rasterio.open(str(dem_path)) as src:
        dem = src.read(1)
        dem_profile = src.profile.copy()
        out_shape, transform = src.shape, src.transform
    inside = geometry_mask(
        gpd.read_file(str(watershed_shp)).geometry,
        out_shape=out_shape,
        transform=transform,
        invert=True,
    )
    box_dem = np.where(valid_cells(dem, dem_profile.get("nodata")), dem, DEM_NODATA).astype(
        dem.dtype
    )
    outputs: list[tuple[Path | str, np.ndarray, dict, float]] = [
        (paths.watershed_box_buff_dem, box_dem, dem_profile, DEM_NODATA),
    ]
    for src_path, names in (
        (correc_path, ("watershed_box_buff_fill", "watershed_buff_fill", "watershed_fill")),
        (direc_path, ("watershed_box_buff_direc", "watershed_buff_direc", "watershed_direc")),
    ):
        with rasterio.open(str(src_path)) as src:
            values = src.read(1)
            profile = src.profile.copy()
        nodata = DEM_NODATA if profile.get("nodata") is None else float(profile["nodata"])
        box_name, buff_name, watershed_name = names
        outputs.append((getattr(paths, box_name), values, profile, nodata))
        masked = np.where(inside, values, nodata).astype(values.dtype)
        outputs.append((getattr(paths, buff_name), masked, profile, nodata))
        outputs.append((getattr(paths, watershed_name), masked, profile, nodata))
    masked_dem = np.where(inside, box_dem, DEM_NODATA).astype(dem.dtype)
    outputs.append((paths.watershed_buff_dem, masked_dem, dem_profile, DEM_NODATA))
    outputs.append((paths.watershed_dem, masked_dem, dem_profile, DEM_NODATA))
    for dst, values, profile, nodata in outputs:
        write_band(dst, values, profile, crs=crs_project, nodata=nodata)
    _write_contour(tool, watershed_shp=watershed_shp, paths=paths)


def build_domain_rasters(
    *,
    dem_path: str | Path,
    correc_path: str | Path,
    direc_path: str | Path,
    watershed_shp: str | Path,
    watershed_buff_shp: str | Path,
    paths: GeographicPaths,
    crs_project: str | None = None,
    backend: object | None = None,
    domain_is_the_dem: bool = False,
) -> DomainRasterProducts:
    """Build the raster bundle consumed by solvers and post-processing.

    Inputs are the regional DEM/flow products, watershed polygons, and
    canonical geographic paths. Outputs preserve historical filenames, CRS
    handling, and nodata conventions so existing MODFLOW and reporting code can
    consume the artifacts unchanged. ``domain_is_the_dem`` says the domain is
    the extent of the DEM (``kind = "dem"`` or ``"bbox"``), cut by one mask of
    its footprint.
    """
    tool = resolve_delineation_backend(backend)
    if domain_is_the_dem:
        _mask_with_the_footprint(
            tool,
            dem_path=dem_path,
            correc_path=correc_path,
            direc_path=direc_path,
            watershed_shp=watershed_shp,
            paths=paths,
            crs_project=crs_project,
        )
        ensure_crs(paths.watershed_contour_tif, crs_project)
        return _products(paths)
    _cut_to_the_polygons(
        dem_path=dem_path,
        correc_path=correc_path,
        direc_path=direc_path,
        watershed_shp=watershed_shp,
        watershed_buff_shp=watershed_buff_shp,
        paths=paths,
        crs_project=crs_project,
    )
    _write_contour(tool, watershed_shp=watershed_shp, paths=paths)
    ensure_crs(paths.watershed_contour_tif, crs_project)
    return _products(paths)


def _products(paths: GeographicPaths) -> DomainRasterProducts:
    """The bundle of paths ``build_domain_rasters`` has written."""
    return DomainRasterProducts(
        watershed_box_buff_dem=paths.watershed_box_buff_dem,
        watershed_box_buff_fill=paths.watershed_box_buff_fill,
        watershed_box_buff_direc=paths.watershed_box_buff_direc,
        watershed_buff_dem=paths.watershed_buff_dem,
        watershed_buff_fill=paths.watershed_buff_fill,
        watershed_buff_direc=paths.watershed_buff_direc,
        watershed_dem=paths.watershed_dem,
        watershed_fill=paths.watershed_fill,
        watershed_direc=paths.watershed_direc,
        watershed_contour_tif=paths.watershed_contour_tif,
    )
