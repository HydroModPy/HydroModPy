"""What the data step loaded reaches the Model: one recharge path, the DEM-grid rasters.

The data step loads every variable once, for a dated run (a `[simulation.time]` window)
and an undated one alike: an undated run gives its recharge the window of one sample at
the start of the run, 1970-01-01, and `model_of` reads only `step.loaded`. A synthetic
recharge series is generated in mm/day whatever the `units` of
`[flow.sinks_sources.recharge]` says; the `units` of the flow section read its own
`values`. The substratum and layer base rasters reach the column on the DEM grid of the
site, by the name their source declared.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import numpy as np
import pytest

from hydromodpy.call import Call
from hydromodpy.config.load import load
from hydromodpy.pipeline.data import data_of
from hydromodpy.pipeline.mesh import mesh_of, structures_of
from hydromodpy.pipeline.run import model_of, solver_of
from hydromodpy.pipeline.site import site_of
from hydromodpy.units import to_si

PROJECTS = Path(__file__).parent / "projects"

DATED = """
[simulation.time]
start_datetime = 2000-01-01 00:00:00
end_datetime = 2000-12-31 00:00:00
step_value = 1
step_unit = "year"
"""

SUBSTRATUM_PROJECT = """
[workflow]
mode = "simulation"

[geographic]
source_mode = "synthetic"
crs_project = "EPSG:2154"

[geographic.synthetic]
case_id = "example_synthetic"

[geographic.synthetic.grid]
length_x = 1000.0
length_y = 1000.0
nx = 20
ny = 20

[geographic.synthetic.topography]
kind = "linear"
base_elevation = 20.0
right_to_left_amplitude = 5.0

[domain.depth_model]
kind = "raster_substratum"
offset = 0.0

[domain.layers]
nlay = 1

[data]
types = ["substratum"]

[[data.substratum.sources]]
source = "file"
path = "sub.tif"

[flow]
flow_regime = "steady"
param_list = ["K"]

[flow.param.K.field]
id = "K"
kind = "homogeneous"
unit = "m/s"
value = 0.0001

[flow.bc.drainage]
enabled = true
id = "drainage"
value = 0.0
description = "Drain boundary condition on top"
units = "m2/s"
kind = "drain"
data_value = false
application_domain = "top"

[flow.ic]

[flow.sinks_sources.recharge]
enabled = true
values = 0.8
units = "mm/day"

[transport]

[simulation]
name = "sub_run"

[[simulation.process]]
id = "flow_main"
kind = "flow"
solvers = ["modflow6"]

[simulation.results]
keep_solver_files = true

[solver]

[display]
enabled = false

[observation]
"""

LAYERS_PROJECT = (
    SUBSTRATUM_PROJECT.replace(
        'kind = "raster_substratum"\noffset = 0.0', 'kind = "constant_thickness"\nthickness = 20.0'
    )
    .replace(
        "[domain.layers]\nnlay = 1",
        '[domain.layers]\ngenmtd_lay = "surfaces"\npinch_out = "keep_min_thickness"\n\n'
        '[[domain.layers.layer]]\nname = "upper"\nsurface = "b1"\n\n'
        '[[domain.layers.layer]]\nname = "middle"\nsurface = "b2"\n\n'
        '[[domain.layers.layer]]\nname = "lower"',
    )
    .replace(
        '[data]\ntypes = ["substratum"]\n\n[[data.substratum.sources]]\nsource = "file"\npath = "sub.tif"',
        '[data]\ntypes = ["layer_base"]\n\n[[data.layer_base.sources]]\nsource = "file"\nname = "b1"\npath = "b1.tif"\n\n'
        '[[data.layer_base.sources]]\nsource = "file"\nname = "b2"\npath = "b2.tif"',
    )
    .replace('name = "sub_run"', 'name = "layers_run"')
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


def model_of_folder(folder: Path):
    """The Model of a project folder, through the steps a run does before the solve."""
    config = load(folder / "project.toml")
    call = Call.local(folder)
    site = site_of(config.geographic, config.data, call)
    step = data_of(config, site, call)
    structures = structures_of(config.mesh, config.flow, config.domain, step.loaded, site, folder)
    grid = mesh_of(config.mesh, config.geographic, site, call, structures)
    solver, options = solver_of(config)
    return model_of(config, call, site, grid, solver, options, step), step, site


def dupuit_text() -> str:
    return (PROJECTS / "dupuit_uniform_recharge_1d.toml").read_text(encoding="utf-8")


def test_a_dated_and_an_undated_run_give_the_model_the_same_recharge(scratch):
    base = dupuit_text()
    undated, step_u, _ = model_of_folder(write_project(scratch, "undated", base, {}))
    dated, step_d, _ = model_of_folder(write_project(scratch, "dated", base + DATED, {}))
    # one sample at the start of the run for the undated one, a daily series for the dated
    assert step_u.loaded["recharge"].records[0].stamps.tolist() == [
        np.datetime64("1970-01-01T00:00:00")
    ]
    assert step_u.loaded["recharge"].records[0].unit == "mm/day"
    assert len(step_d.loaded["recharge"].records[0].stamps) == 366  # 2000 is a leap year
    expected = to_si(3.0, "mm/day", "velocity")
    assert np.allclose(undated.recharge, expected, rtol=1e-12)
    assert np.allclose(dated.recharge, expected, rtol=1e-12)
    assert np.allclose(undated.recharge, dated.recharge, rtol=1e-12)


def test_a_synthetic_recharge_reads_mm_day_whatever_the_flow_units_say(scratch):
    text = dupuit_text().replace('first_clim = "mean"', 'first_clim = "mean"\nunits = "m/s"')
    text = text.replace("    3.0,\n]", "    1e-8,\n]")
    undated, _, _ = model_of_folder(write_project(scratch, "ms_undated", text, {}))
    dated, _, _ = model_of_folder(write_project(scratch, "ms_dated", text + DATED, {}))
    expected = to_si(1e-8, "mm/day", "velocity")
    assert np.allclose(undated.recharge, expected, rtol=1e-12)
    assert np.allclose(dated.recharge, expected, rtol=1e-12)
    assert np.allclose(undated.recharge, dated.recharge, rtol=1e-12)
    assert not np.allclose(undated.recharge, 1e-8, rtol=0.0, atol=1e-20)  # not the flow units


def test_a_raster_substratum_project_builds_a_model_whose_botm_follows_the_raster(scratch):
    same = np.tile(np.linspace(2.0, 8.0, 20), (20, 1))
    model, _, site = model_of_folder(
        write_project(scratch, "same", SUBSTRATUM_PROJECT, {"sub.tif": same})
    )
    botm = np.asarray(model.column.botm).reshape(site.shape)
    assert np.allclose(botm, same)

    fine = np.tile(np.linspace(2.0, 8.0, 40), (40, 1))
    model, _, site = model_of_folder(
        write_project(scratch, "fine", SUBSTRATUM_PROJECT, {"sub.tif": fine})
    )
    botm = np.asarray(model.column.botm).reshape(site.shape)
    expected = fine.reshape(20, 2, 20, 2).mean(axis=(1, 3))  # average, the raster is finer
    assert np.allclose(botm, expected)


def test_a_layering_by_surfaces_reads_its_layer_bases_by_name(scratch):
    rasters = {"b1.tif": np.full((20, 20), 12.0), "b2.tif": np.full((20, 20), 6.0)}
    model, step, site = model_of_folder(write_project(scratch, "layers", LAYERS_PROJECT, rasters))
    assert [getattr(r, "name", None) for r in step.loaded["layer_base"].rasters] == ["b1", "b2"]
    botm = np.asarray(model.column.botm).reshape(3, *site.shape)
    assert np.allclose(botm[0], 12.0)
    assert np.allclose(botm[1], 6.0)


def test_a_stream_network_runs_without_the_drainage_boundary(scratch: Path):
    """`route_drainage` is true by default: with no drain there is no water to route."""
    text = (PROJECTS / "island_transient.toml").read_text()
    head, rest = text.split("[flow.bc.drainage]")
    reach = "{{ length = 20.0, width = 1.0, slope = 0.01, top = {top}, cell = {{ kind = 'cell', cell = [0, 15, {column}] }}, {link} }}"
    first = reach.format(top=9.0, column=17, link="downstream = [2]")
    second = reach.format(top=8.0, column=18, link="upstream = [1]")
    path = scratch / "project.toml"
    path.write_text(
        head
        + rest[rest.index("[flow.ic]") :]
        + f"\n[flow.sinks_sources.sfr.main]\nenabled = true\nreaches = [{first}, {second}]\n"
    )
    config = load(path)
    call = Call.local(scratch)
    site = site_of(config.geographic, config.data, call)
    grid = mesh_of(config.mesh, config.geographic, site, call)
    name, options = solver_of(config)
    model = model_of(config, call, site, grid, name, options, data_of(config, site, call))
    assert model.rivers[0].n == 2
    assert not [row for row in model.transfers if row.from_kind == "drain"]


def test_a_homogeneous_recharge_is_the_catchment_mean_of_its_grid(scratch: Path):
    """The demo square under two pixels of 1 and 3 mm/day: 2 mm/day on every cell, not zero."""
    import dataclasses

    import xarray as xr

    from hydromodpy.data.source import Loaded

    text = (PROJECTS / "demo_mf6.toml").read_text()
    text = text.replace('values = 0.8\nunits = "mm/day"\n', 'spatial_mode = "homogeneous"\n')
    (scratch / "project.toml").write_text(text)
    config = load(scratch / "project.toml")
    call = Call.local(scratch)
    site = site_of(config.geographic, config.data, call)
    x0, y0, x1, y1 = site.bounds
    quarter, days = (x1 - x0) / 4, np.arange("2000-01-01", "2001-01-01", dtype="datetime64[D]")
    rates = np.broadcast_to(np.array([1.0, 3.0]), (days.size, 1, 2))
    grid_of_rain = xr.Dataset(
        {"recharge": (("time", "y", "x"), rates)},
        coords={"time": days, "y": [(y0 + y1) / 2], "x": [x0 + quarter, x1 - quarter]},
        attrs={"crs": site.crs},
    )
    step = data_of(config, site, call)
    loaded = step.loaded | {"recharge": Loaded("recharge", fields=(grid_of_rain,))}
    grid = mesh_of(config.mesh, config.geographic, site, call)
    name, options = solver_of(config)
    model = model_of(
        config, call, site, grid, name, options, dataclasses.replace(step, loaded=loaded)
    )
    np.testing.assert_allclose(model.recharge, to_si(2.0, "mm/day", "velocity"))
