"""The ground step of a run: the corrections of the DEM the project declares.

Each scenario is a small valley DEM on disk, delineated by the numpy D8 engine: a road
embankment across the channel, a pit on the channel bed, a lake polygon. With
`[geographic.crossings]` on, the notch lowers the embankment and the site is delineated
again on the notched ground; with `[geographic.bed_regularization]` on, the bed fitted on
the channel tree never rises downstream. With every switch off, nothing changes: same
arrays, no report. The ETP of a `[data.etp] formula` is computed from the loaded
temperature after the data step.
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import numpy as np
import pytest

ROWS, COLS, DX = 40, 30, 25.0
XMIN, YMAX = 300000.0, 6800600.0
CHANNEL_COL = 15
DAM_ROW = 20
PIT_ROW = 24

PROJECT = """
export = []
[workflow]
mode = "simulation"
[site]
name = "g"
[geographic]
source_mode = "standard"
crs_project = "EPSG:2154"
terrain_engine = "numpy_d8"
[geographic.catchment]
kind = "from_outlet_coord"
x_outlet = {outlet_x}
y_outlet = {outlet_y}
snap_dist = 60.0
buff_area = "10%"
[geographic.river_network]
enabled = true
threshold_mode = "cells"
threshold_cells = 25.0
[geographic.crossings]
enabled = {crossings}
path = "{folder}/crossings.gpkg"
[geographic.enforce_lakes]
enabled = {lakes}
lake_geometry_path = "{folder}/lakes.gpkg"
[geographic.bed_regularization]
enabled = {bed}
[domain]
[domain.layers]
nlay = 1
[domain.depth_model]
kind = "flat_substratum"
substratum_elevation = 0.0
[data]
types = []
[[data.dem.sources]]
source = "file"
path = "{folder}/dem.tif"
[flow]
flow_regime = "steady"
param_list = []
[flow.param]
[flow.bc]
[flow.ic]
[flow.sinks_sources.recharge]
enabled = true
values = 1.0
units = "mm/day"
[transport]
[simulation]
name = "g"
[[simulation.process]]
id = "p"
kind = "flow"
solvers = ["modflow6"]
[simulation.results]
keep_solver_files = true
[solver]
[display]
enabled = false
[observation]
[mesh]
engine = "regular"
cell_size = 100.0
"""


def valley_dem(dam: bool, pit: bool) -> np.ndarray:
    """A valley running south along `CHANNEL_COL`: `dam` raises a road embankment across
    the channel at `DAM_ROW`, `pit` digs a hole on the channel at `PIT_ROW`."""
    rows, cols = np.mgrid[0:ROWS, 0:COLS]
    z = 100.0 - 0.5 * rows + 2.0 * np.abs(cols - CHANNEL_COL)
    if dam:
        z[DAM_ROW, CHANNEL_COL - 2 : CHANNEL_COL + 4] += 8.0
    if pit:
        z[PIT_ROW, CHANNEL_COL] -= 6.0
    return z.astype("float32")


def write_inputs(folder: Path, dam: bool = True, pit: bool = False, valleys: int = 0) -> None:
    """The DEM and the crossings layer of one scenario, on disk in `folder`.

    `valleys` adds as many valleys at the west of the DEM, out of the catchment.
    """
    import geopandas as gpd
    import rasterio
    from rasterio.transform import from_origin
    from shapely.geometry import LineString, Point

    z, west = valley_dem(dam, pit), XMIN
    if valleys:
        z = np.hstack([valley_dem(False, False)] * valleys + [z])
        west = XMIN - valleys * COLS * DX
    with rasterio.open(
        folder / "dem.tif",
        "w",
        driver="GTiff",
        width=z.shape[1],
        height=ROWS,
        count=1,
        dtype="float32",
        transform=from_origin(west, YMAX, DX, DX),
        crs="EPSG:2154",
        nodata=-9999.0,
    ) as dst:
        dst.write(z, 1)
    y_dam = YMAX - (DAM_ROW + 0.5) * DX
    gpd.GeoDataFrame(
        {"kind": ["road", "road"], "name": ["RD_DAM", "FAR_AWAY"], "drop_m": [0.0, 0.0]},
        geometry=[
            LineString(
                [(XMIN + (CHANNEL_COL - 2.5) * DX, y_dam), (XMIN + (CHANNEL_COL + 3.5) * DX, y_dam)]
            ),
            # farther than snap_radius from the channel tree: left alone, with its name
            Point(XMIN + 10.5 * DX, YMAX - 5.5 * DX),
        ],
        crs="EPSG:2154",
    ).to_file(folder / "crossings.gpkg", driver="GPKG")
    from shapely.geometry import box

    gpd.GeoDataFrame(
        geometry=[
            box(
                XMIN + (CHANNEL_COL - 0.5) * DX,
                YMAX - 30.5 * DX,
                XMIN + (CHANNEL_COL + 0.5) * DX,
                YMAX - 26.5 * DX,
            )
        ],
        crs="EPSG:2154",
    ).to_file(folder / "lakes.gpkg", driver="GPKG")


def run_ground(
    scratch: Path,
    name: str,
    *,
    crossings: bool,
    bed: bool,
    lakes: bool = False,
    dam: bool = True,
    pit: bool = False,
    valleys: int = 0,
    extra: str = "",
    project: str = PROJECT,
):
    """One scenario: the project written and loaded, the site built, the ground step run."""
    from hydromodpy.call import Call
    from hydromodpy.config.load import load
    from hydromodpy.pipeline.ground import ground_of, write_reports
    from hydromodpy.pipeline.site import site_of

    folder = scratch / name
    folder.mkdir(parents=True, exist_ok=True)
    write_inputs(folder, dam=dam, pit=pit, valleys=valleys)
    text = project.format(
        folder=folder,
        outlet_x=XMIN + (CHANNEL_COL + 0.5) * DX,
        outlet_y=YMAX - (ROWS - 0.5) * DX,
        crossings=str(crossings).lower(),
        bed=str(bed).lower(),
        lakes=str(lakes).lower(),
    )
    (folder / "project.toml").write_text(text + extra, encoding="utf-8")
    config = load(folder / "project.toml")
    call = Call.local(folder)
    site = site_of(config.geographic, config.data, call)
    ground = ground_of(config, call, site, {})
    write_reports(call.root, ground)
    return config, call, site, ground


def receivers(site) -> np.ndarray:
    """Flat index each cell drains to (-1 when it drains nowhere), from the D8 codes."""
    from hydromodpy.terrain.engine import D8_WBT

    codes = np.asarray(site.pointer.values)
    rows, cols = codes.shape
    out = np.full(codes.shape, -1, dtype=np.int64)
    here = np.arange(rows * cols).reshape(codes.shape)
    for code, (drow, dcol) in D8_WBT.items():
        hit = codes == code
        r0, r1 = max(-drow, 0), rows - max(drow, 0)
        c0, c1 = max(-dcol, 0), cols - max(dcol, 0)
        inside = np.zeros(codes.shape, bool)
        inside[r0:r1, c0:c1] = True
        out[hit & inside] = (here + drow * cols + dcol)[hit & inside]
    return out.ravel()


def channel_of(site) -> np.ndarray:
    """The boolean channel mask of the site, flattened."""
    return (np.asarray(site.rasters["dem_streams_full"].values) > 0).ravel()


def test_a_road_dam_is_notched_and_the_channel_drains_to_the_outlet(scratch):
    _config, _call, site, ground = run_ground(scratch, "notch", crossings=True, bed=False)
    report = ground.notch_report
    assert report is not None
    # the embankment is lowered, capped by max_depth, and the report names the crossing
    assert report.pixels_lowered > 0
    assert report.notched == {"road": 1}
    assert report.max_lowering_m == pytest.approx(3.0)  # max_depth of [geographic.crossings]
    skipped = {skip.name: skip for skip in report.skipped_detail}
    assert "FAR_AWAY" in skipped and skipped["FAR_AWAY"].reason == "off_channel"
    # the site was delineated again on the notched ground: exactly the lowered pixels moved
    changed = np.argwhere(np.asarray(ground.site.dem) != np.asarray(site.dem))
    assert len(changed) == report.pixels_lowered
    assert np.all(np.abs(changed[:, 0] - DAM_ROW) <= 1)  # the embankment band
    assert np.all(
        np.asarray(ground.site.dem)[tuple(changed.T)] < np.asarray(site.dem)[tuple(changed.T)]
    )
    # every channel cell of the final site walks down the pointer to the outlet
    rec = receivers(ground.site)
    outlet = np.ravel_multi_index(
        (
            int((YMAX - ground.site.outlet[1]) / DX - 0.5),
            int((ground.site.outlet[0] - XMIN) / DX - 0.5),
        ),
        (ROWS, COLS),
    )
    channel = channel_of(ground.site)
    for cell in np.flatnonzero(channel):
        at, steps = int(cell), 0
        while at != outlet and rec[at] >= 0 and steps <= rec.size:
            at = int(rec[at])
            steps += 1
        assert at == outlet
    # the report is written, closed with the area after
    document = json.loads((scratch / "notch" / "dem_ground_crossings.json").read_text())
    assert document["notched"] == {"road": 1}
    assert document["catchment_area_km2_after"] == pytest.approx(
        float(ground.site.metadata["catch_area"])
    )


def test_with_the_switch_off_the_ground_is_the_raw_one(scratch):
    _config, _call, site, ground = run_ground(scratch, "off", crossings=False, bed=False)
    assert ground.notch_report is None and ground.bed is None
    assert ground.site is site
    assert np.array_equal(ground.site.dem, site.dem)
    assert not list((scratch / "off").glob("dem_ground*"))


def test_the_regularized_bed_never_rises_downstream(scratch):
    _config, _call, site, ground = run_ground(scratch, "bed", crossings=False, bed=True, pit=True)
    assert ground.bed is not None and ground.bed_report is not None
    rec = receivers(ground.site)
    up = channel_of(ground.site) & (rec >= 0)
    flat = np.arange(ROWS * COLS)
    raw = np.asarray(site.dem, dtype=float).ravel()
    bed = np.asarray(ground.bed.values, dtype=float).ravel()
    # the pit is a rise of the raw ground along the channel tree, the fit removes it
    assert np.count_nonzero(raw[rec[up]] > raw[flat[up]] + 1e-6) >= 1
    assert np.count_nonzero(bed[rec[up]] > bed[flat[up]] + 1e-6) == 0
    assert ground.bed_report.rises_after_fit == 0
    assert (scratch / "bed" / "dem_ground_bed.json").exists()


def test_the_corrections_reach_a_catchment_smaller_than_its_dem(scratch):
    """The DEM holds six other valleys, 4.5 km of them: the notch and the bed are those of the
    valley alone, and the model builds with its traced streams."""
    from hydromodpy.pipeline.data import data_of
    from hydromodpy.pipeline.mesh import mesh_of
    from hydromodpy.pipeline.run import model_of, model_site_of, solver_of

    sfr = "\n[flow.sinks_sources.sfr.main]\nenabled = true\nwidth = { kind = 'constant', value = 1.0 }\n"
    alone = run_ground(scratch, "alone", crossings=True, bed=True, pit=True)[3]
    config, call, _site, ground = run_ground(
        scratch, "beside", crossings=True, bed=True, pit=True, valleys=6, extra=sfr
    )
    assert ground.site.dem.shape[1] < 2 * COLS
    assert ground.notch_report.pixels_lowered == alone.notch_report.pixels_lowered > 0
    assert ground.bed_report.lowered == alone.bed_report.lowered > 0
    assert ground.bed.values.shape == (ROWS, 7 * COLS)
    np.testing.assert_allclose(ground.bed.values[:, 6 * COLS :], alone.bed.values)
    site = model_site_of(ground.site, ground)
    assert site.dem.shape == ground.site.dem.shape
    assert not np.array_equal(site.dem, ground.site.dem, equal_nan=True)
    grid = mesh_of(config.mesh, config.geographic, site, call)
    name, options = solver_of(config)
    model = model_of(config, call, site, grid, name, options, data_of(config, site, call))
    assert model.rivers[0].n > 0 and model.descent.channel.any()


def test_a_relative_polygon_is_read_again_by_the_second_delineation(scratch):
    import geopandas as gpd
    from shapely.geometry import box

    folder = scratch / "polygon"
    folder.mkdir()
    square = box(XMIN + 5 * DX, YMAX - 38 * DX, XMIN + 25 * DX, YMAX - 2 * DX)
    gpd.GeoDataFrame(geometry=[square], crs="EPSG:2154").to_file(folder / "shed.gpkg")
    outlet = PROJECT[PROJECT.index('kind = "from_outlet_coord"') : PROJECT.index("buff_area")]
    polygon = 'kind = "from_polyg_shp"\npolyg_shp_path = "shed.gpkg"\n'
    ground = run_ground(
        scratch, "polygon", crossings=True, bed=False, project=PROJECT.replace(outlet, polygon)
    )[3]
    assert ground.notch_report.pixels_lowered > 0


def test_a_loaded_layer_without_a_crossing_notches_nothing(scratch):
    import geopandas as gpd

    from hydromodpy.data.source import Loaded
    from hydromodpy.pipeline.ground import ground_of

    config, call, site, _ground = run_ground(scratch, "none", crossings=True, bed=False)
    empty = gpd.GeoDataFrame({"kind": []}, geometry=[], crs="EPSG:2154")
    ground = ground_of(config, call, site, {"crossings": Loaded("crossings", features=empty)})
    assert ground.site is site and ground.notch_report is None


def test_an_enforced_lake_keeps_its_ground(scratch):
    _config, _call, site, ground = run_ground(
        scratch, "lake", crossings=False, bed=True, lakes=True, pit=True
    )
    assert ground.bed is not None
    # the lake polygon covers the channel rows 27..30: the bed leaves those pixels alone
    rows, cols = np.mgrid[0:ROWS, 0:COLS]
    in_lake = (rows >= 27) & (rows <= 30) & (cols == CHANNEL_COL)
    bed = np.asarray(ground.bed.values, dtype=float)
    raw = np.asarray(ground.site.dem, dtype=float)
    assert np.array_equal(bed[in_lake], raw[in_lake])
    assert ground.bed_report.lake_pixels > 0


def test_an_etp_formula_gives_a_positive_summer_etp(scratch):
    """`[data.etp] formula` is computed from the loaded temperature after the data step."""
    from types import SimpleNamespace

    import xarray as xr

    from hydromodpy.call import Bounds, Call
    from hydromodpy.config.schema import data_class
    from hydromodpy.model.column import DomainOptions
    from hydromodpy.model.flow import FlowOptions
    from hydromodpy.pipeline.data import data_of
    from hydromodpy.terrain import TERRAIN_ENGINES
    from hydromodpy.terrain.delineate import build_site
    from hydromodpy.terrain.site import GeographicOptions

    folder = scratch / "etp"
    folder.mkdir(parents=True, exist_ok=True)
    days = np.arange("2000-07-01", "2000-08-01", dtype="datetime64[D]")
    x = XMIN + (np.arange(4) + 0.5) * 250.0
    y = YMAX - (np.arange(4) + 0.5) * 250.0
    temperature = 22.0 + 3.0 * np.sin(2 * np.pi * np.arange(31) / 31.0)[:, None, None] * np.ones(
        (31, 4, 4)
    )
    dataset = xr.Dataset(
        {"temperature": (("time", "y", "x"), temperature)},
        coords={"time": days, "y": y, "x": x},
        attrs={"crs": "EPSG:2154"},
    )
    dataset["temperature"].attrs.update(units="degC", nodata=-9999.0)
    dataset.to_netcdf(folder / "t.nc")
    data = data_class().model_validate(
        {
            "types": ["temperature"],
            "temperature": {"sources": [{"source": "file", "path": "t.nc"}]},
            "etp": {"formula": "oudin"},
        }
    )
    options = GeographicOptions.model_validate(
        {
            "source_mode": "synthetic",
            "synthetic": {
                "grid": {
                    "length_x": 1000.0,
                    "length_y": 1000.0,
                    "nx": 4,
                    "ny": 4,
                    "xmin": XMIN,
                    "ymin": YMAX - 1000.0,
                },
                "topography": {"kind": "flat", "base_elevation": 10.0},
            },
        }
    )
    site = build_site(options, None, TERRAIN_ENGINES["numpy_d8"], folder / "work")
    call = Call.local(folder)
    call = dataclasses.replace(call, bounds=Bounds(hosts=frozenset()))
    config = SimpleNamespace(
        data=data,
        domain=DomainOptions(),
        flow=FlowOptions(),
        simulation=None,
        recharge_estimates=None,
    )
    step = data_of(config, site, call)
    etp = step.loaded["etp"].fields[0]["etp"]
    assert etp.dims == ("time", "y", "x")
    july = etp.sel(time=slice("2000-07-01", "2000-07-31"))
    assert float(july.min()) > 0.0  # July in Brittany: the Oudin ETP is positive
    assert float(july.max()) < 10.0  # mm/day, a plausible summer ETP
    assert "formula" in step.loaded["etp"].fields[0].attrs["source"]
