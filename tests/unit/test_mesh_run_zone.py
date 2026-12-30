"""A [[mesh.zones]] entry with `run` reads a previous run and refines where its field passed.

The zone is the cells of the run where the water table came shallower than `below`, or
where the seepage went above `above`, at some step: the minimum and the maximum of the
field over time, per cell. The selected cells are outlined in polygons, and the size
field refines inside them only.
"""

from __future__ import annotations

from dataclasses import replace

import numpy as np
import pytest
from shapely.geometry import LineString, box

from hydromodpy.call import Call
from hydromodpy.errors import ConfigError, NotFoundError
from hydromodpy.grid import Grid
from hydromodpy.mesh.inputs import RasterGrid
from hydromodpy.mesh.options import MeshOptions
from hydromodpy.mesh.regular import quad_grid
from hydromodpy.mesh.sizing import (
    RunField,
    SizeTerm,
    build_size_field,
    refinement_regions,
)
from hydromodpy.pipeline.mesh import mesh_inputs, run_field_of
from hydromodpy.terrain.delineate import synthetic_domain
from hydromodpy.terrain.dem import Raster
from hydromodpy.terrain.site import SiteOptions
from hydromodpy.terrain.streams import ORDER_FULL
from tests.unit.run_folders import make_run

N, DX = 4, 10.0
AREA = DX * DX


def small_grid() -> Grid:
    """A 4 x 4 grid of 10 m cells from (0, 0) to (40, 40)."""
    vertices, cells = quad_grid(N, N, DX, DX, 0.0, 0.0)
    return Grid(
        vertices=vertices, cells=cells, centres=vertices[cells].mean(axis=1), engine="regular"
    )


def raster_grid() -> RasterGrid:
    return RasterGrid(0.0, N * DX, 0.0, N * DX, DX, DX, N, N, "EPSG:2154")


def zone(**keys):
    return {"run": "coarse", "field": "water_table_depth", "below": 2.0, "cell_size": 20.0, **keys}


def test_run_field_of_reads_the_extremes_over_time(scratch):
    # the ground is at 60 m, the water table climbs from 50 to 61 m, cells 16 to 19 are inactive
    field = run_field_of(make_run(scratch), "water_table_depth")
    assert field.maximum[:16].tolist() == [10.0] * 16
    assert field.minimum[:16].tolist() == [0.0] * 16
    assert np.isnan(field.minimum[16:]).all()


def test_run_field_of_refuses_a_field_the_run_does_not_hold(scratch):
    with pytest.raises(NotFoundError, match="did not compute drain_outflow"):
        run_field_of(make_run(scratch), "seepage")


def test_a_run_zone_outlines_the_cells_that_passed_the_threshold():
    grid = small_grid()
    depth = np.full(grid.n_cells, 8.0)
    depth[:4] = 1.0  # the first row of cells, y from 30 to 40
    field = RunField(
        run="coarse",
        vertices=grid.vertices,
        cells=grid.cells,
        minimum=depth,
        maximum=depth,
    )
    options = MeshOptions.model_validate({"engine": "voronoi", "zones": [zone()]})
    (region,), notes = refinement_regions(
        options.zones, raster_grid(), run_fields={("coarse", "water_table_depth"): field}
    )
    assert notes == ()
    assert region.region.equals(box(0.0, 30.0, 40.0, 40.0))
    assert region.cell_size_m == 20.0 and region.ramp_m == 40.0


def test_the_size_field_refines_inside_the_run_zone_only():
    grid = small_grid()
    depth = np.full(grid.n_cells, 8.0)
    depth[:4] = 1.0
    field = RunField(
        run="coarse", vertices=grid.vertices, cells=grid.cells, minimum=depth, maximum=depth
    )
    options = MeshOptions.model_validate({"engine": "voronoi", "zones": [zone()]})
    (region,), _ = refinement_regions(
        options.zones, raster_grid(), run_fields={("coarse", "water_table_depth"): field}
    )
    terms = [SizeTerm("zone:0", region.region, region.cell_size_m, region.ramp_m)]
    size = build_size_field(
        raster_grid(), h0=40.0, h_floor=DX, terms=terms, outside=None, max_slope=0.5
    )
    inside = size.values[0, :]  # the first row of pixels, y from 30 to 40: inside the zone
    outside = size.values[3, :]  # the last row, 30 m away: the ramp, not the zone size
    assert np.all(inside == pytest.approx(20.0))
    assert np.all(outside == pytest.approx(35.0))


def synthetic_site():
    site = SiteOptions.model_validate(
        {
            "synthetic": {
                "size": [40.0, 40.0],
                "cells": [N, N],
                "corner": [0.0, 0.0],
                "shape": "flat",
                "base_elevation": 10.0,
            }
        }
    )
    return site, synthetic_domain(site)


def test_the_mesh_step_outlines_a_previous_run(scratch):
    site_options, site = synthetic_site()
    options = MeshOptions.model_validate(
        {
            "engine": "voronoi",
            "cell_size": 10.0,
            "families": {"rivers": "none"},
            "zones": [zone()],
        }
    )
    call = Call.local(scratch)
    with pytest.raises(ConfigError, match=r"\[\[mesh.zones\]\] run = 'coarse' is no run"):
        mesh_inputs(options, site_options, site, call)
    make_run(scratch, "coarse")
    inputs, _outlet = mesh_inputs(options, site_options, site, call)
    (region,) = inputs.zones
    # four rows of five came close to the ground, the last one holds the inactive cells
    assert region.region.equals(box(0.0, 10.0, 40.0, 50.0))


def test_the_orders_of_the_rivers_are_cut_to_the_dem_of_the_site(scratch):
    """The order raster covers the routed DEM, one pixel wider on each side than the site."""
    import geopandas as gpd

    site_options, site = synthetic_site()
    routed = np.zeros((N + 2, N + 2), dtype=np.int16)
    routed[1:-1, 2] = [1, 1, 2, 2]
    wide = Raster(routed, (DX, 0.0, -DX, 0.0, -DX, (N + 1) * DX), "EPSG:2154", -32768.0)
    river = LineString([(15.0, 40.0), (15.0, 0.0)])
    site = replace(
        site,
        network=gpd.GeoDataFrame(geometry=[river], crs="EPSG:2154"),
        rasters={ORDER_FULL: wide},
    )
    options = MeshOptions.model_validate(
        {"engine": "voronoi", "cell_size": 40.0, "rivers": {"by_order": {1: 10.0, 2: 20.0}}}
    )
    site_options = site_options.model_construct(outlet=None, synthetic=None, extent="box")
    inputs, _outlet = mesh_inputs(options, site_options, site, Call.local(scratch))
    assert inputs.river_orders.shape == (N, N)
    assert inputs.river_orders[:, 1].tolist() == [1, 1, 2, 2]
