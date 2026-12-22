"""A map keeps the name its project gives it, whatever its file is called, on every mesh.

K and Sy come from two GeoTIFF named after nothing the model knows. Each cell away from the step of
the map must carry the value of its pixel, and the run must solve with it.
"""

from __future__ import annotations

import numpy as np
import pytest

from hydromodpy.pipeline.run import run
from tests.small_project import small

WEST = {"K": 1e-4, "Sy": 0.02}
EAST = {"K": 1e-5, "Sy": 0.10}
PIXEL_M = 50.0


def write_map(path, west: float, east: float) -> None:
    """A raster of 1 km with one value on each side of x = 500 m."""
    import rasterio
    from rasterio.transform import from_origin

    n = int(1000 / PIXEL_M)
    values = np.full((n, n), east, dtype="float32")
    values[:, : n // 2] = west
    path.parent.mkdir(parents=True, exist_ok=True)
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        width=n,
        height=n,
        count=1,
        dtype="float32",
        crs="EPSG:2154",
        transform=from_origin(0.0, 1000.0, PIXEL_M, PIXEL_M),
    ) as out:
        out.write(values, 1)


@pytest.mark.parametrize("engine", ["regular", "triangle", "voronoi"])
def test_k_and_sy_from_geotiff_on_three_meshes(scratch, engine):
    write_map(scratch / "maps" / "essai_2024_v3.tif", WEST["K"], EAST["K"])
    write_map(scratch / "maps" / "porosite.tif", WEST["Sy"], EAST["Sy"])
    done = run(
        small(
            scratch,
            f'mesh.engine="{engine}"',
            "mesh.cell_size=100",
            'data.maps.k_mesure="maps/essai_2024_v3.tif"',
            'data.maps.drainage={path="maps/porosite.tif"}',
            'model.K={map="k_mesure", unit="m/s"}',
            'model.Sy={map="drainage"}',
        )
    )
    x = done.grid().centres[:, 0]
    away = np.abs(x - 500.0) > 100.0
    assert away.sum() > 50
    for name, field in (("K", "hydraulic_conductivity"), ("Sy", "specific_yield")):
        found = done.field(field).values[0]
        expected = np.where(x < 500.0, WEST[name], EAST[name])
        np.testing.assert_allclose(found[away], expected[away], rtol=1e-4)
    assert np.isfinite(done.field("head").values).all()
    named = {row["path"] for row in done.provenance()["inputs"]}
    assert {"maps/essai_2024_v3.tif", "maps/porosite.tif"} <= named
