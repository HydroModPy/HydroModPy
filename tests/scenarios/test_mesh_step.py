"""The mesh step of a run: the contacts a vector geology map gives to the engine, and the
quality warnings logged at the build of the mesh.

A synthetic square site, two geology polygons sharing the edge x = 500 read by a
heterogeneous parameter: the engine with exact faces follows that contact. A triangulation
read from a `.msh` file with a sliver triangle makes the build warn, and never refuses
the mesh.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import numpy as np
import pytest

PROJECT = """
export = []
[workflow]
mode = "simulation"
[site]
name = "m"
[geographic]
source_mode = "synthetic"
[geographic.synthetic]
case_id = "m"
[geographic.synthetic.grid]
length_x = 1000.0
length_y = 1000.0
nx = 20
ny = 20
[geographic.synthetic.topography]
kind = "flat"
base_elevation = 10.0
[domain]
[domain.layers]
nlay = 1
[domain.depth_model]
kind = "flat_substratum"
substratum_elevation = 0.0
[data]
types = ["geology"]
[flow]
flow_regime = "steady"
param_list = ["K"]
[flow.param.K.field]
id = "K"
kind = "heterogeneous"
field_spatial_id = "geo"
unit = "m/s"
values = {{a = 1.0e-4, b = 2.0e-4}}
[flow.bc]
[flow.ic]
[flow.sinks_sources.recharge]
enabled = true
values = 1.0
units = "mm/day"
[transport]
[simulation]
name = "m"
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
engine = "{engine}"
cell_size = 100.0
{extra}
[domain.supports.geo]
kind = "geology"
"""


def project(scratch: Path, name: str, engine: str, extra: str = "") -> Path:
    folder = scratch / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "project.toml").write_text(
        PROJECT.format(engine=engine, extra=extra), encoding="utf-8"
    )
    return folder


def two_polygons(scratch: Path):
    """A vector geology map of two polygons sharing the edge x = 500, in EPSG:2154."""
    import geopandas as gpd
    from shapely.geometry import box

    frame = gpd.GeoDataFrame(
        {"zone_key": ["a", "b"]},
        geometry=[box(0.0, 0.0, 500.0, 1000.0), box(500.0, 0.0, 1000.0, 1000.0)],
        crs="EPSG:2154",
    )
    frame.to_file(scratch / "geo.gpkg", driver="GPKG")
    return frame


def steps_of(folder: Path, loaded: dict):
    """The config, the call, the site and the structures of one project folder."""
    from hydromodpy.call import Call
    from hydromodpy.config.load import load
    from hydromodpy.pipeline.mesh import structures_of
    from hydromodpy.pipeline.site import site_of

    config = load(folder / "project.toml")
    call = Call.local(folder)
    site = site_of(config.geographic, config.data, call)
    structures = structures_of(config.mesh, config.flow, config.domain, loaded, site, folder)
    return config, call, site, structures


def test_two_geology_polygons_give_their_contact_to_the_voronoi_engine(scratch):
    from hydromodpy.data.source import Loaded
    from hydromodpy.pipeline.mesh import mesh_of

    folder = project(scratch, "geo", "voronoi")
    loaded = {"geology": Loaded("geology", features=two_polygons(scratch))}
    config, call, site, structures = steps_of(folder, loaded)
    contacts = structures.contacts
    assert contacts is not None
    # the shared edge of the two polygons is the contact the mesh follows
    (line,) = contacts.lines
    assert line.equals_exact(
        __import__("shapely").geometry.LineString([(500.0, 0.0), (500.0, 1000.0)]), 0.0
    )
    assert contacts.zone_left == ("a",) and contacts.zone_right == ("b",)
    grid = mesh_of(config.mesh, config.geographic, site, call, structures)
    assert "geology" in grid.faces.names
    assert set(grid.zone_names) == {"a", "b"}
    assert set(np.unique(grid.cell_zone).tolist()) >= {0, 1}


def test_a_raster_geology_map_gives_no_contact(scratch):
    from hydromodpy.data.source import Loaded
    from hydromodpy.terrain.dem import Raster

    folder = project(scratch, "raster_geo", "voronoi")
    raster = Raster(
        np.where(np.arange(20)[None, :] < 10, 1, 2).astype("float32"),
        (50.0, 0.0, 0.0, 0.0, -50.0, 1000.0),
        "EPSG:2154",
        -9999.0,
    )
    loaded = {"geology": Loaded("geology", rasters=(raster,))}
    _config, _call, _site, structures = steps_of(folder, loaded)
    assert structures.contacts is None


def test_a_national_map_gives_no_contact(scratch):
    """The outcrops of a 1:50 000 map would set the size of the cells."""
    from hydromodpy.data.source import Loaded, Provenance

    folder = project(scratch, "national", "voronoi")
    origin = Provenance("geology_brgm_50k", "https://brgm.fr", datetime(2026, 1, 1), "0" * 64)
    loaded = {
        "geology": Loaded("geology", features=two_polygons(scratch), provenance=(origin,)),
    }
    assert steps_of(folder, loaded)[3].contacts is None


def test_the_quality_of_the_mesh_is_warned_at_its_build(scratch):
    from hydromodpy.mesh.msh import Triangulation, write_msh
    from hydromodpy.pipeline.mesh import mesh_of

    folder = project(
        scratch,
        "sliver",
        "triangle",
        extra='[mesh.triangle]\npath = "sliver.msh"',
    )
    # one sliver triangle among right ones: a corner under 20 degrees
    sliver = Triangulation(
        np.array([[0.0, 0.0], [1000.0, 0.0], [1000.0, 1000.0], [0.0, 1000.0], [500.0, 5.0]]),
        np.array([[0, 1, 4], [1, 2, 4], [2, 3, 4], [3, 0, 4]], dtype=np.int64),
    )
    write_msh(folder / "sliver.msh", sliver)
    config, call, site, structures = steps_of(folder, {})
    with pytest.warns(UserWarning, match="mesh quality"):
        grid = mesh_of(config.mesh, config.geographic, site, call, structures)
    assert grid.engine == "triangle"  # warned, never refused
