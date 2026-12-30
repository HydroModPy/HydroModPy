"""What the data step loaded reaches the Model: one recharge path, the DEM-grid rasters.

The data step loads every variable once, for a dated run (a `[run]` window) and an
undated one alike: an undated run gives its recharge the window of one sample at the
start of the run, 1970-01-01. A synthetic recharge series is generated in mm/day, and the
maps of `[data.maps]` reach the column on the DEM grid of the site, by the name `[model]`
reads them.
"""

from __future__ import annotations

import dataclasses
import shutil
from pathlib import Path

import numpy as np

from hydromodpy.config.load import load, read_assignments
from hydromodpy.data.source import Loaded
from hydromodpy.pipeline.prepare import model_of, prepare
from hydromodpy.units import to_si

PROJECTS = Path(__file__).parent / "projects"

DATED = ('run.start="2000-01-01 00:00:00"', 'run.end="2000-12-31 00:00:00"', 'run.step="1 year"')

SUBSTRATE_PROJECT = """\
[run]
name = "sub_run"

[site]
crs = "EPSG:2154"

[site.synthetic]
size = [1000.0, 1000.0]
cells = [20, 20]
corner = [0.0, 0.0]
shape = "linear"
base_elevation = 20.0
right_to_left_amplitude = 5.0

[data.maps]
sub = { path = "sub.tif" }

[model]
bottom = { map = "sub" }
K = 1e-4
Sy = 0.05
"""

LAYERS_PROJECT = SUBSTRATE_PROJECT.replace(
    'sub = { path = "sub.tif" }', 'b1 = { path = "b1.tif" }\nb2 = { path = "b2.tif" }'
).replace(
    'bottom = { map = "sub" }\nK = 1e-4\nSy = 0.05',
    """K = 1e-4
Sy = 0.05
thickness = 20.0

[model.layers]
pinch_out = "keep_min_thickness"

[[model.layers.surfaces]]
name = "upper"
map = "b1"

[[model.layers.surfaces]]
name = "middle"
map = "b2"

[[model.layers.surfaces]]
name = "lower"
""",
)


def write_project(scratch: Path, name: str, text: str, rasters: dict[str, np.ndarray]) -> Path:
    """One project folder in the scratch, its rasters written on the grid they are given."""
    import rasterio
    from rasterio.transform import from_origin

    folder = scratch / name
    folder.mkdir(parents=True)
    (folder / "project.toml").write_text(text, encoding="utf-8")
    for fname, values in rasters.items():
        rows, cols = values.shape
        dx = 1000.0 / cols
        with rasterio.open(
            folder / fname,
            "w",
            driver="GTiff",
            width=cols,
            height=rows,
            count=1,
            dtype="float64",
            transform=from_origin(0.0, rows * dx, dx, dx),
            crs="EPSG:2154",
            nodata=-9999.0,
        ) as dst:
            dst.write(values, 1)
    return folder


def dupuit_file(scratch: Path) -> Path:
    path = scratch / "project.toml"
    shutil.copy(PROJECTS / "dupuit_uniform_recharge_1d.toml", path)
    return path


def test_a_dated_and_an_undated_run_give_the_model_the_same_recharge(scratch):
    base = dupuit_file(scratch)
    undated = prepare(load(base))
    dated = prepare(load(base, set=read_assignments(DATED)))
    # one sample at the start of the run for the undated one, a daily series for the dated
    assert undated.step.loaded["recharge"].records[0].stamps.tolist() == [
        np.datetime64("1970-01-01T00:00:00")
    ]
    assert undated.step.loaded["recharge"].records[0].unit == "mm/day"
    assert len(dated.step.loaded["recharge"].records[0].stamps) == 366  # 2000 is a leap year
    expected = to_si(3.0, "mm/day", "velocity")
    assert np.allclose(undated.model.recharge, expected, rtol=1e-12)
    assert np.allclose(dated.model.recharge, expected, rtol=1e-12)
    assert np.allclose(undated.model.recharge, dated.model.recharge, rtol=1e-12)


def test_a_synthetic_recharge_reads_mm_day(scratch):
    """The values of `source = "synthetic"` are mm/day, never the unit of [model]."""
    path = dupuit_file(scratch)
    path.write_text(path.read_text().replace("values = [3.0]", "values = [1e-8]"))
    undated = prepare(load(path))
    dated = prepare(load(path, set=read_assignments(DATED)))
    expected = to_si(1e-8, "mm/day", "velocity")
    assert np.allclose(undated.model.recharge, expected, rtol=1e-12)
    assert np.allclose(dated.model.recharge, expected, rtol=1e-12)
    assert not np.allclose(undated.model.recharge, 1e-8, rtol=0.0, atol=1e-20)  # not m/s


def test_a_raster_substratum_project_builds_a_model_whose_botm_follows_the_raster(scratch):
    same = np.tile(np.linspace(2.0, 8.0, 20), (20, 1))
    folder = write_project(scratch, "same", SUBSTRATE_PROJECT, {"sub.tif": same})
    prepared = prepare(load(folder / "project.toml"))
    botm = np.asarray(prepared.model.column.botm).reshape(prepared.site.dem.shape)
    assert np.allclose(botm, same)

    fine = np.tile(np.linspace(2.0, 8.0, 40), (40, 1))
    folder = write_project(scratch, "fine", SUBSTRATE_PROJECT, {"sub.tif": fine})
    prepared = prepare(load(folder / "project.toml"))
    botm = np.asarray(prepared.model.column.botm).reshape(prepared.site.dem.shape)
    expected = fine.reshape(20, 2, 20, 2).mean(axis=(1, 3))  # average, the raster is finer
    assert np.allclose(botm, expected)


def test_a_layering_by_surfaces_reads_its_layer_bases_by_name(scratch):
    rasters = {"b1.tif": np.full((20, 20), 12.0), "b2.tif": np.full((20, 20), 6.0)}
    folder = write_project(scratch, "layers", LAYERS_PROJECT, rasters)
    prepared = prepare(load(folder / "project.toml"))
    assert [r.name for r in prepared.step.loaded["maps"].rasters] == ["b1", "b2"]
    botm = np.asarray(prepared.model.column.botm).reshape(3, *prepared.site.dem.shape)
    assert np.allclose(botm[0], 12.0)
    assert np.allclose(botm[1], 6.0)


def test_a_stream_network_runs_without_a_drain(scratch: Path):
    """No drain is declared: there is no water to route, and the two reaches hold."""
    text = (PROJECTS / "island_transient.toml").read_text().replace("drain = {}", "drain = false")
    text += (
        "\n[model.streams.main]\n"
        "reaches = [\n"
        "  { length = 20.0, width = 1.0, slope = 0.01, top = 9.0, cell = [15, 17], downstream = [2] },\n"
        "  { length = 20.0, width = 1.0, slope = 0.01, top = 8.0, cell = [15, 18], upstream = [1] },\n"
        "]\n"
    )
    path = scratch / "project.toml"
    path.write_text(text)
    model = prepare(load(path)).model
    assert model.rivers[0].n == 2
    assert not [row for row in model.transfers if row.from_kind == "drain"]


def test_a_uniform_spread_gives_the_recharge_its_catchment_mean(scratch: Path):
    """The demo square under two pixels of 1 and 3 mm/day: 2 mm/day on every cell, not zero."""
    import xarray as xr

    shutil.copy(PROJECTS / "demo_mf6.toml", scratch / "project.toml")
    project = load(
        scratch / "project.toml", set=read_assignments(['model.recharge={spread="uniform"}'])
    )
    prepared = prepare(project)
    site = prepared.site
    x0, y0, x1, y1 = site.bounds
    quarter, days = (x1 - x0) / 4, np.arange("2000-01-01", "2001-01-01", dtype="datetime64[D]")
    rates = np.broadcast_to(np.array([1.0, 3.0]), (days.size, 1, 2))
    grid_of_rain = xr.Dataset(
        {"recharge": (("time", "y", "x"), rates)},
        coords={"time": days, "y": [(y0 + y1) / 2], "x": [x0 + quarter, x1 - quarter]},
        attrs={"crs": site.crs},
    )
    step = dataclasses.replace(
        prepared.step,
        loaded={**prepared.step.loaded, "recharge": Loaded("recharge", fields=(grid_of_rain,))},
    )
    model = model_of(project, prepared.call, prepared.site, prepared.grid, step)
    np.testing.assert_allclose(model.recharge, to_si(2.0, "mm/day", "velocity"))
