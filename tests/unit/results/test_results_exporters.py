"""Format of the files ``export_run`` writes: NetCDF, GeoTIFF, GeoPackage and Shapefile.

Each test writes one request to an exact ``file`` under the exports of the run,
and the format follows its extension. Coordinates are in meters of the run CRS
(EPSG:2154) unless a request asks for another one. What a request writes by default,
by kind and by date, is pinned in
``tests/unit/results/test_an_export_request_writes_what_it_names.py``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import geopandas as gpd
import numpy as np
import pandas as pd
import pytest
import rasterio
import xarray as xr
from pydantic import ValidationError
from pyproj import CRS, Transformer
from rasterio.enums import Resampling

from hydromodpy.core.exceptions import ExportError
from hydromodpy.results import field_registry
from hydromodpy.results.catalog.facade import Catalog
from hydromodpy.results.catalog.indexer import rebuild_index
from hydromodpy.results.exporters import request as request_module
from hydromodpy.results.exporters.export_spec import ExportRequest
from hydromodpy.results.exporters.geotiff import _resampling_for
from hydromodpy.results.exporters.netcdf import export_netcdf
from hydromodpy.results.exporters.request import export_data_requests, export_run
from hydromodpy.results.storage.run_store import RunStore
from hydromodpy.results.storage.sealing import seal_completed
from tests._helpers.run_stores import open_run_store


class _Run:
    """The run of a test: written through its store, sealed and indexed at its first export.

    A test may add data before it exports; the run is sealed once, as a run is.
    """

    def __init__(self, project: Path, store: RunStore) -> None:
        self.project = project
        self.exports = store.run_dir / "exports"
        self._store: RunStore | None = store

    def write_field(self, sid: str, *args: Any, **kwargs: Any) -> None:
        self._open().write_field(sid, *args, **kwargs)

    def write_timeseries(self, sid: str, *args: Any, **kwargs: Any) -> None:
        self._open().write_timeseries(sid, *args, **kwargs)

    def write_crs(self, sid: str, *args: Any, **kwargs: Any) -> None:
        self._open().write_crs(sid, *args, **kwargs)

    def _open(self) -> RunStore:
        if self._store is None:
            raise AssertionError("the run is sealed: write before the first export")
        return self._store

    def export(self, sid: str, request: ExportRequest) -> list[Path]:
        with self._catalog() as catalog:
            return export_run(catalog, sid, request)

    def export_all(self, sid: str, requests: list[ExportRequest]) -> list[Path]:
        with self._catalog() as catalog:
            return export_data_requests(catalog, sid, requests)

    def _catalog(self) -> Catalog:
        if self._store is not None:
            seal_completed(self._store)
            rebuild_index(self.project)
            self._store = None
        return Catalog(self.project)


def _export(run: _Run, sid: str, **request: Any) -> Path:
    """Write one request that names its file under the exports and return that file."""
    if isinstance(request.get("file"), Path):
        request["file"] = request["file"].relative_to(run.exports)
    (written,) = run.export(sid, ExportRequest(**request))
    return written


@pytest.fixture
def catalog_with_data(tmp_path):
    """One run with a 6-triangle mesh, a head field on 2 layers, and a discharge series."""
    project = tmp_path / "workspace"
    n_cells, n_layers, n_ts = 6, 2, 3
    c = open_run_store(
        project,
        "demo",
        n_cells=n_cells,
        n_layers=n_layers,
        n_timesteps=n_ts,
        solver="modflow_nwt",
        crs_epsg=2154,
        crs_wkt="EPSG:2154",
    )
    sid = c.sim_id

    # Triangle mesh (6 triangles, 7 nodes)
    verts = np.array(
        [
            [0.0, 0.0],
            [1.0, 0.0],
            [0.5, 0.8],
            [1.5, 0.8],
            [0.8, 1.8],
            [2.0, 0.4],
            [1.8, 1.6],
        ],
        dtype="float64",
    )

    # 6 cells as triangles; pad connectivity to max_vpf=4 with fill=-1
    conn = np.array(
        [
            [0, 1, 2, -1],
            [1, 3, 2, -1],
            [2, 3, 4, -1],
            [1, 5, 3, -1],
            [3, 6, 4, -1],
            [3, 5, 6, -1],
        ],
        dtype="int32",
    )

    z_intf = np.array([10.0, 5.0, 0.0])
    c.write_mesh(sid, verts, conn, z_intf)
    c.write_time(sid, np.array([0, 86400, 172800], dtype="int64"))
    c.write_crs(sid, crs_wkt="EPSG:2154", epsg_code=2154)

    rng = np.random.default_rng(42)
    for t in range(n_ts):
        head = rng.uniform(3.0, 12.0, (n_layers, n_cells))
        c.write_field(sid, "head", t, head, n_timesteps=n_ts if t == 0 else None)

    # Timeseries
    idx = pd.date_range("2020-01-01", periods=10, freq="D")
    q = pd.Series(rng.random(10), index=idx, name="discharge")
    c.write_timeseries(sid, "outlet", "discharge", q, unit="m3/s")
    run = _Run(project, c)
    yield run, sid, run.exports


def test_a_netcdf_for_qgis_names_one_layer(catalog_with_data):
    # MDAL, what QGIS reads a mesh with, binds a dataset to the face
    # dimension and ignores an array carrying a third one.
    catalog, sid, exports = catalog_with_data
    out = exports / "one.nc"
    _export(catalog, sid, variable="head", file=out, layer=1)
    ds = xr.open_dataset(out, decode_times=False)
    assert ds["head"].dims == ("time", "n_face")
    assert int(ds["layer"]) == 1
    whole = exports / "whole.nc"
    _export(catalog, sid, variable="head", file=whole)
    with xr.open_dataset(whole, decode_times=False) as every:
        np.testing.assert_array_equal(ds["head"].values, every["head"].sel(layer=1).values)
    ds.close()


def test_a_geotiff_holds_its_nodata_value(catalog_with_data):
    catalog, sid, exports = catalog_with_data
    out = exports / "nodata.tif"
    _export(catalog, sid, variable="head", file=out, time=0, layer=0, nodata=-1.0)

    with rasterio.open(str(out)) as src:
        assert src.nodata == -1.0


def test_a_geotiff_writes_a_cell_without_value_as_its_nodata(catalog_with_data):
    # An inactive cell holds NaN in the store; the raster declares -1 and must hold it.
    catalog, sid, exports = catalog_with_data
    head = np.full((2, 6), 7.0)
    head[0, 0] = np.nan
    catalog.write_field(sid, "head", 0, head)
    out = exports / "inactive.tif"
    _export(catalog, sid, variable="head", file=out, time=0, layer=0, nodata=-1.0)

    with rasterio.open(str(out)) as src:
        band = src.read(1)
        (inside_cell_0,) = next(src.sample([(0.5, 0.25)]))
    assert not np.isnan(band).any()
    assert inside_cell_0 == -1.0
    assert set(np.unique(band)) == {-1.0, 7.0}


def test_a_geotiff_resolution_left_out_follows_the_mesh(catalog_with_data):
    catalog, sid, exports = catalog_with_data
    out = exports / "auto.tif"

    assert _export(catalog, sid, variable="head", file=out, time=0, layer=0).exists()


REFUSED_REQUESTS = [
    pytest.param(
        {"file": "top.tif", "time": 0},
        ValueError,
        "holds 2 layers and a GeoTIFF holds one",
        id="geotiff without a layer",
    ),
    pytest.param(
        {"file": "cells.shp", "time": 0},
        ValueError,
        "Write layer = 0",
        id="shapefile without a layer",
    ),
    pytest.param(
        {"file": "cells.gpkg", "time": 0}, ValueError, "Write layer = 0", id="gpkg without a layer"
    ),
    pytest.param(
        {"file": "out.pq", "format": "parquet"}, ValidationError, "format", id="unknown format"
    ),
    pytest.param(
        {"file": "missing.nc", "variable": "nonexistent_field"},
        ExportError,
        "no run can export 'nonexistent_field'",
        id="a name no run holds",
    ),
]


def test_an_unknown_format_is_refused_before_any_io(catalog_with_data):
    _catalog, _sid, exports = catalog_with_data

    # The absolute file is refused too, so both errors are raised at construction.
    with pytest.raises(ValidationError):
        ExportRequest(variable="head", format="parquet", file=exports / "out.pq")


@pytest.mark.parametrize(("request_fields", "error", "message"), REFUSED_REQUESTS)
def test_refused_requests(catalog_with_data, request_fields, error, message):
    catalog, sid, exports = catalog_with_data
    fields = {"variable": "head"} | request_fields
    fields["file"] = exports / fields["file"]

    with pytest.raises(error, match=message):
        _export(catalog, sid, **fields)


def test_netcdf_crs_is_restated_the_way_mdal_reads_it(catalog_with_data):
    catalog, sid, exports = catalog_with_data
    catalog.write_crs(sid, crs_wkt=CRS.from_epsg(2154).to_wkt(), epsg_code=2154)

    out = exports / "crs.nc"
    _export(catalog, sid, variable="head", file=out)

    ds = xr.open_dataset(out, decode_times=False)
    try:
        # The CF grid mapping stays, and carries WKT2 as it should.
        assert ds["crs"].attrs["crs_wkt"].startswith("PROJCRS[")
        # MDAL follows the grid mapping of the nodes to this variable, reads
        # epsg, then wkt as WKT1 only. Without them it keeps no CRS at all and
        # QGIS draws the mesh nowhere near the catchment.
        assert ds["node_x"].attrs["grid_mapping"] == "crs"
        assert ds["crs"].attrs["epsg"] == 2154
        assert ds["crs"].attrs["wkt"].startswith("PROJCS[")
    finally:
        ds.close()


def test_a_failed_export_leaves_the_previous_file_alone(catalog_with_data, monkeypatch):
    catalog, sid, exports = catalog_with_data
    out = exports / "kept.nc"
    _export(catalog, sid, variable="head", file=out)
    before = out.read_bytes()

    def fail_midway(self, path, *args, **kwargs):
        Path(path).write_bytes(b"half a file")
        raise OSError("no space left on device")

    monkeypatch.setattr(xr.Dataset, "to_netcdf", fail_midway)
    with pytest.raises(OSError):
        _export(catalog, sid, variable="head", file=out)

    assert out.read_bytes() == before
    assert not (exports / "kept.nc.tmp").exists()


@pytest.fixture
def catalog_on_lambert93(tmp_path):
    """A catalog whose mesh really sits in Lambert-93, with two contrasted fields.

    Reprojection only says something on coordinates that are valid in the source
    CRS, so this mesh covers a 1 km square of the Nancon catchment: a continuous
    field (head, in m) and a categorical one (seepage_mask, 0/1).
    """
    project = tmp_path / "workspace"
    c = open_run_store(
        project, "demo", n_cells=4, n_layers=1, n_timesteps=1, crs_epsg=2154, crs_wkt="EPSG:2154"
    )
    sid = c.sim_id

    x0, y0, step = 385000.0, 6814000.0, 500.0
    verts = np.array(
        [[x0 + i * step, y0 + j * step] for j in range(3) for i in range(3)],
        dtype="float64",
    )
    conn = np.array(
        [[0, 1, 4, 3], [1, 2, 5, 4], [3, 4, 7, 6], [4, 5, 8, 7]],
        dtype="int32",
    )
    c.write_mesh(sid, verts, conn, np.array([50.0, 0.0]))
    c.write_time(sid, np.array([0], dtype="int64"))
    c.write_crs(sid, crs_wkt="EPSG:2154", epsg_code=2154)
    c.write_field(sid, "head", 0, np.array([[12.5, 14.25, 16.75, 19.0]]), n_timesteps=1)
    c.write_field(
        sid,
        "seepage_mask",
        0,
        np.array([0.0, 1.0, 1.0, 0.0]),
        n_timesteps=1,
        subgroup="derived",
    )
    run = _Run(project, c)
    yield run, sid, run.exports, (x0, y0, x0 + 2 * step, y0 + 2 * step)


def test_a_netcdf_of_one_layer_is_a_mesh_qgis_reads(catalog_on_lambert93):
    # MDAL, what QGIS reads a mesh with, keeps a dataset on (time, n_face) or
    # (n_face) only, and drops the whole mesh when one array is a byte.
    catalog, sid, exports, _ = catalog_on_lambert93
    out = exports / "qgis.nc"
    _export(catalog, sid, variable="head", file=out)
    with xr.open_dataset(out, decode_times=False, decode_coords=False) as ds:
        assert ds["head"].dims == ("time", "n_face")
        assert ds["head"].attrs["coordinates"] == "face_x face_y layer"
        assert int(ds["layer"]) == 0
        # A scalar xarray coordinate would be named on the nodes too, and MDAL
        # then reads no face.
        assert "coordinates" not in ds["node_x"].attrs

    idomain = exports / "idomain.nc"
    export_netcdf(
        exports.parent / "fields.zarr",
        sid,
        ["idomain"],
        idomain,
        values={"idomain": np.ones((1, 4), dtype=np.int8)},
    )
    with xr.open_dataset(idomain, decode_times=False) as ds:
        assert ds["idomain"].dims == ("n_face",)
        assert ds["idomain"].dtype == np.int32


def _lonlat_envelope(bounds: tuple[float, float, float, float]) -> tuple[float, ...]:
    """Lon/lat envelope of a Lambert-93 rectangle, corner by corner.

    Meridian convergence rotates the rectangle: the westernmost point is a
    different corner from the southernmost one, so the envelope is not
    the transform of (xmin, ymin) and (xmax, ymax).
    """
    xmin, ymin, xmax, ymax = bounds
    to_wgs84 = Transformer.from_crs("EPSG:2154", "EPSG:4326", always_xy=True)
    lons, lats = to_wgs84.transform([xmin, xmin, xmax, xmax], [ymin, ymax, ymin, ymax])
    return min(lons), min(lats), max(lons), max(lats)


# 'crs' reprojects the export. It used to only relabel it.


def test_raster_keeps_the_native_grid(catalog_on_lambert93):
    catalog, sid, exports, bounds = catalog_on_lambert93
    out = exports / "native.tif"
    _export(catalog, sid, variable="head", file=out, time=0, resolution=100.0)

    with rasterio.open(str(out)) as src:
        assert src.crs.to_epsg() == 2154
        assert tuple(src.bounds) == pytest.approx(bounds)


def test_raster_is_warped_to_another_crs(catalog_on_lambert93):
    catalog, sid, exports, bounds = catalog_on_lambert93
    out = exports / "wgs84.tif"
    _export(catalog, sid, variable="head", file=out, time=0, resolution=0.0005, crs="EPSG:4326")

    lon_min, lat_min, lon_max, lat_max = _lonlat_envelope(bounds)
    with rasterio.open(str(out)) as src:
        assert src.crs.to_epsg() == 4326
        # A relabelled file would still carry meter bounds near 385000. The mesh is
        # rasterized at its 500 m cells, 2 x 2 pixels, and GDAL fits the warped box
        # to its default grid of such a raster, about 0.0045 deg: the box overshoots
        # by up to one of those pixels.
        assert src.bounds.left == pytest.approx(lon_min, abs=5e-3)
        assert src.bounds.right == pytest.approx(lon_max, abs=5e-3)
        assert src.bounds.bottom == pytest.approx(lat_min, abs=5e-3)
        assert src.bounds.top == pytest.approx(lat_max, abs=5e-3)
        # The resolution is read in the units of the output CRS, here degrees.
        assert src.res == pytest.approx((0.0005, 0.0005))
        valid = src.read(1)[src.read(1) != -9999.0]
        # Bilinear interpolates, it does not extrapolate: the warped field
        # stays inside the range of the four cell values.
        assert valid.min() == pytest.approx(12.5, abs=1e-9)
        assert valid.max() == pytest.approx(19.0, abs=1e-9)


def test_vector_is_reprojected(catalog_on_lambert93):
    catalog, sid, exports, bounds = catalog_on_lambert93
    out = exports / "cells_wgs84.gpkg"
    _export(catalog, sid, variable="head", file=out, time=0, crs="EPSG:4326")

    gdf = gpd.read_file(str(out))
    lon_min, lat_min, lon_max, lat_max = _lonlat_envelope(bounds)
    assert gdf.crs.to_epsg() == 4326
    assert len(gdf) == 4
    assert gdf.total_bounds == pytest.approx([lon_min, lat_min, lon_max, lat_max], abs=1e-9)


def test_vector_keeps_the_native_geometries(catalog_on_lambert93):
    catalog, sid, exports, bounds = catalog_on_lambert93
    out = exports / "cells_native.gpkg"
    _export(catalog, sid, variable="head", file=out, time=0)

    gdf = gpd.read_file(str(out))
    assert gdf.crs.to_epsg() == 2154
    assert gdf.total_bounds == pytest.approx(bounds)


def test_the_requests_of_a_run_read_its_native_pixel_once(catalog_on_lambert93, monkeypatch):
    # The native pixel scans the whole mesh: four GeoTIFF of a run must not scan it four times.
    catalog, sid, exports, _bounds = catalog_on_lambert93
    scans = []
    scan = request_module.mesh_quality_values
    monkeypatch.setattr(
        request_module, "mesh_quality_values", lambda *a: scans.append(1) or scan(*a)
    )
    requests = [
        ExportRequest(variable=name, time=0, file=f"{name}.tif")
        for name in ("head", "seepage_mask")
    ]

    written = catalog.export_all(sid, requests)

    assert [path.name for path in written] == ["head.tif", "seepage_mask.tif"]
    assert scans == [1]


def test_resampling_splits_masks_from_continuous_fields():
    mask = field_registry.get("seepage_mask")
    head = field_registry.get("head")
    assert _resampling_for(mask, np.array([0.0, 1.0, 1.0])) is Resampling.nearest
    assert _resampling_for(head, np.array([12.5, 14.25])) is Resampling.bilinear
    # Dimensionless but fractional: a storage coefficient is not a class code.
    porosity = field_registry.get("porosity")
    assert _resampling_for(porosity, np.array([0.1, 0.25])) is Resampling.bilinear
    assert _resampling_for(head, np.array([np.nan, np.nan])) is Resampling.nearest


def test_a_regular_grid_is_placed_by_index_as_the_polygons_burn_it(tmp_path, monkeypatch):
    # A 4 x 3 grid of 25 m cells without its north-east corner, one dry cell and one
    # ring walked clockwise: the fast path must write the raster the polygons gave.
    project = tmp_path / "workspace"
    nx, ny, step, x0, y0 = 4, 3, 25.0, 385000.0, 6814000.0
    cells = [(i, j) for j in range(ny) for i in range(nx) if (i, j) != (nx - 1, ny - 1)]
    store = open_run_store(
        project,
        "grid",
        n_cells=len(cells),
        n_layers=1,
        n_timesteps=1,
        crs_epsg=2154,
        crs_wkt="EPSG:2154",
    )
    sid = store.sim_id
    verts = np.array([[x0 + i * step, y0 + j * step] for j in range(ny + 1) for i in range(nx + 1)])
    conn = np.array([[j * 5 + i, j * 5 + i + 1, j * 5 + i + 6, j * 5 + i + 5] for i, j in cells])
    conn[4] = conn[4, ::-1]
    store.write_mesh(sid, verts, conn.astype("int32"), np.array([50.0, 0.0]))
    store.write_time(sid, np.array([0], dtype="int64"))
    store.write_crs(sid, crs_wkt="EPSG:2154", epsg_code=2154)
    head = np.arange(len(cells), dtype=float)[None, :] + 10.0
    head[0, 6] = np.nan
    store.write_field(sid, "head", 0, head, n_timesteps=1)
    run = _Run(project, store)

    import rasterio.features

    burns = []
    burn = rasterio.features.rasterize
    monkeypatch.setattr(
        rasterio.features, "rasterize", lambda *a, **k: burns.append(1) or burn(*a, **k)
    )
    fast = _export(run, sid, variable="head", file=run.exports / "fast.tif", time=0, nodata=-1.0)
    assert burns == []
    monkeypatch.setattr("hydromodpy.results.exporters.geotiff._pixel_of_cells", lambda *a: None)
    slow = _export(run, sid, variable="head", file=run.exports / "slow.tif", time=0, nodata=-1.0)
    assert burns == [1]

    with rasterio.open(str(fast)) as a, rasterio.open(str(slow)) as b:
        assert a.shape == b.shape == (ny, nx)
        assert a.transform == b.transform
        assert a.crs == b.crs
        assert a.nodata == b.nodata == -1.0
        np.testing.assert_array_equal(a.read(1), b.read(1))
        assert a.read(1)[0, nx - 1] == -1.0
        assert (a.read(1) == -1.0).sum() == 2
