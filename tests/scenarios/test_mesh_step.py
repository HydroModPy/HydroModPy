"""The mesh step of a run: the contacts a vector geology map gives to the engine, and the
quality warnings said at the build of the mesh.

A synthetic square site, two geology polygons sharing the edge x = 500 read by a
heterogeneous parameter: the engine with exact faces follows that contact. A triangulation
read from a `.msh` file with a sliver triangle makes the build warn, and never refuses
the mesh.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

PROJECT = """\
[run]
name = "m"

[site]
crs = "EPSG:2154"

[site.synthetic]
size = [1000.0, 1000.0]
cells = [20, 20]
corner = [0.0, 0.0]
shape = "flat"
base_elevation = 10.0

[data.geology]
sources = [{ source = "file", path = "geo.gpkg", code_column = "zone_key" }]

[mesh]
engine = "{engine}"
cell_size = "100 m"
{extra}

[model]
thickness = "50 m"
K = { zones = "geology", unit = "m/s", values = { a = 1e-4, b = 2e-4 } }
"""


def project(
    scratch: Path, name: str, engine: str, extra: str = "", cell_size: str = "100 m"
) -> Path:
    folder = scratch / name
    folder.mkdir(parents=True, exist_ok=True)
    text = (
        PROJECT.replace("{engine}", engine)
        .replace('cell_size = "100 m"', f'cell_size = "{cell_size}"')
        .replace("{extra}", extra)
    )
    (folder / "project.toml").write_text(text, encoding="utf-8")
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
    from hydromodpy.pipeline.prepare import prepare

    config = load(folder / "project.toml")
    call = Call.local(folder)
    site = prepare(config, call, until="site").site
    structures = structures_of(config.mesh, config.model, loaded, site, folder)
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
    import shapely

    (line,) = contacts.lines
    assert line.equals_exact(shapely.geometry.LineString([(500.0, 0.0), (500.0, 1000.0)]), 0.0)
    assert contacts.zone_left == ("a",) and contacts.zone_right == ("b",)
    grid = mesh_of(config.mesh, config.site, site, call, structures)
    assert "geology" in grid.faces.names
    assert set(grid.zone_names) == {"a", "b"}
    assert set(np.unique(grid.cell_zone).tolist()) >= {0, 1}


def test_a_raster_geology_map_gives_no_contact(scratch):
    from hydromodpy.data.geology import GeologyLoaded
    from hydromodpy.terrain.dem import Raster

    folder = project(scratch, "raster_geo", "voronoi")
    raster = Raster(
        np.where(np.arange(20)[None, :] < 10, 1, 2).astype("float32"),
        (50.0, 0.0, 0.0, 0.0, -50.0, 1000.0),
        "EPSG:2154",
        -9999.0,
    )
    loaded = {"geology": GeologyLoaded("geology", rasters=(raster,))}
    _config, _call, _site, structures = steps_of(folder, loaded)
    assert structures.contacts is None


def test_a_national_map_gives_no_contact(scratch):
    """The outcrops of a 1:50 000 map would set the size of the cells."""
    from datetime import datetime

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

    folder = project(scratch, "sliver", "triangle", extra='path = "sliver.msh"')
    # one sliver triangle among right ones: a corner under 20 degrees
    sliver = Triangulation(
        np.array([[0.0, 0.0], [1000.0, 0.0], [1000.0, 1000.0], [0.0, 1000.0], [500.0, 5.0]]),
        np.array([[0, 1, 4], [1, 2, 4], [2, 3, 4], [3, 0, 4]], dtype=np.int64),
    )
    write_msh(folder / "sliver.msh", sliver)
    config, call, site, structures = steps_of(folder, {})
    with pytest.warns(UserWarning, match="mesh quality"):
        grid = mesh_of(config.mesh, config.site, site, call, structures)
    assert grid.engine == "triangle"  # warned, never refused


@pytest.mark.parametrize("engine", ["triangle", "voronoi"])
def test_a_read_mesh_without_river_groups_matches_traced_rivers_for_stream_boundary(
    scratch, engine
):
    from hydromodpy.call import Call
    from hydromodpy.mesh.msh import Triangulation, write_msh
    from hydromodpy.mesh.options import MeshOptions
    from hydromodpy.model.boundaries import resolve_cells
    from hydromodpy.model.options import ModelOptions
    from hydromodpy.pipeline.mesh import mesh_of, structures_of
    from hydromodpy.terrain.dem import Site
    from hydromodpy.terrain.site import SiteOptions

    folder = scratch / f"read_stream_{engine}"
    folder.mkdir(parents=True, exist_ok=True)
    # 10 x 10 triangulation on [0, 100] x [0, 100] with horizontal edges along y = 50, no labels.
    xs = np.linspace(0.0, 100.0, 11)
    ys = np.linspace(0.0, 100.0, 11)
    gx, gy = np.meshgrid(xs, ys)
    verts = np.column_stack([gx.ravel(), gy.ravel()])
    tris = []
    for r in range(10):
        for c in range(10):
            i = r * 11 + c
            tris.append([i, i + 1, i + 12])
            tris.append([i, i + 12, i + 11])
    write_msh(folder / "grid.msh", Triangulation(verts, np.asarray(tris, dtype=np.int64)))

    # A 10 x 10 site on [0, 100] x [0, 100] with a traced east-west river along y = 50.
    import geopandas as gpd
    from shapely.geometry import LineString, box

    dem = np.full((10, 10), 10.0)
    network = gpd.GeoDataFrame(
        {"FID": [1], "STRM_VAL": [1]},
        geometry=[LineString([(0.0, 50.0), (100.0, 50.0)])],
        crs="EPSG:2154",
    )
    site = Site(
        dem=dem,
        xmin=0.0,
        ymax=100.0,
        dx=10.0,
        dy=10.0,
        crs="EPSG:2154",
        nodata=-9999.0,
        outline=box(0.0, 0.0, 100.0, 100.0),
        network=network,
    )
    site_options = SiteOptions.model_validate({"extent": "box", "crs": "EPSG:2154"})
    mesh_options = MeshOptions.model_validate({"engine": engine, "path": "grid.msh"})
    model_options = ModelOptions.model_validate(
        {"boundaries": {"stream": {"cells": "stream", "value": 5.0}}}
    )
    structures = structures_of(mesh_options, model_options, {}, site, folder)
    grid = mesh_of(mesh_options, site_options, site, Call.local(folder), structures)
    stream_cells = resolve_cells(grid, "stream", "model.boundaries.stream")
    assert stream_cells.size > 0


def test_planner_and_zone_notes_warn_at_mesh_build(scratch):
    import geopandas as gpd
    from shapely.geometry import box

    from hydromodpy.pipeline.mesh import mesh_of

    # 1. Size clipped to the 50 m DEM pixel on triangle -> warns and kept in grid.notes.
    folder = project(scratch, "floor_note", "triangle", cell_size="10 m")
    config, call, site, structures = steps_of(folder, {})
    with pytest.warns(UserWarning, match=r"finer than the 50\.00 m floor \(DEM pixel\)"):
        grid = mesh_of(config.mesh, config.site, site, call, structures)
    assert any("floor (DEM pixel)" in note for note in grid.notes)

    # 2. Polygon zone without CRS and finer than DEM pixel on voronoi -> both warn and stay in grid.notes.
    folder2 = project(
        scratch,
        "zone_crs_note",
        "voronoi",
        extra='[[mesh.zones]]\npolygon = "zone.gpkg"\ncell_size = "10 m"\n',
    )
    gpd.GeoDataFrame(geometry=[box(200.0, 200.0, 400.0, 400.0)]).to_file(
        folder2 / "zone.gpkg", driver="GPKG"
    )
    config2, call2, site2, structures2 = steps_of(folder2, {})
    with pytest.warns(UserWarning, match="has no CRS") as caught:
        grid2 = mesh_of(config2.mesh, config2.site, site2, call2, structures2)
    messages = [str(w.message) for w in caught]
    assert any("has no CRS" in m for m in messages)
    assert any("size term 'zone:0'" in m and "floor (DEM pixel)" in m for m in messages)
    assert any("has no CRS" in note for note in grid2.notes)
    assert any("size term 'zone:0'" in note for note in grid2.notes)


def test_two_geology_polygons_give_their_contact_to_regular_and_read_meshes(scratch):
    from hydromodpy.data.source import Loaded
    from hydromodpy.mesh.msh import Triangulation, write_msh
    from hydromodpy.pipeline.mesh import mesh_of

    loaded = {"geology": Loaded("geology", features=two_polygons(scratch))}

    # Regular engine: contact becomes a staircase of faces in grid.faces.
    folder_reg = project(scratch, "geo_reg", "regular")
    config, call, site, structures = steps_of(folder_reg, loaded)
    assert structures.contacts is not None
    grid_reg = mesh_of(config.mesh, config.site, site, call, structures)
    assert "geology" in grid_reg.faces.names

    # Read triangle mesh with an edge along x = 500: matched to the vector contact.
    folder_read = project(scratch, "geo_read", "triangle", extra='path = "box.msh"')
    verts = np.array(
        [
            [0.0, 0.0],
            [500.0, 0.0],
            [1000.0, 0.0],
            [0.0, 1000.0],
            [500.0, 1000.0],
            [1000.0, 1000.0],
        ]
    )
    tris = np.array([[0, 1, 4], [0, 4, 3], [1, 2, 5], [1, 5, 4]], dtype=np.int64)
    write_msh(folder_read / "box.msh", Triangulation(verts, tris))
    config_r, call_r, site_r, structures_r = steps_of(folder_read, loaded)
    assert structures_r.contacts is not None
    grid_read = mesh_of(config_r.mesh, config_r.site, site_r, call_r, structures_r)
    assert "geology" in grid_read.faces.names
    assert set(grid_read.zone_names) == {"a", "b"}
    assert set(np.unique(grid_read.cell_zone).tolist()) == {0, 1}
