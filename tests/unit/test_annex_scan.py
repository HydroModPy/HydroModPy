"""The catchment scan: find_catchments on a synthetic DEM with the numpy engine.

The DEM is two cones on a 25 m grid, so the border scan gives the rim components and
the tile scan gives one outlet per tile with the spacing kept. Whitebox never runs
here, so this file runs under xdist with the others.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
from shapely.geometry import box

from hydromodpy.errors import ConfigError, DataError, TerrainError
from hydromodpy.terrain.dem import Raster
from hydromodpy_annex.catchment_scan import find_catchments, scan_figure

N = 80
CELL = 25.0
TRANSFORM = (CELL, 0.0, 1000.0, 0.0, -CELL, 3000.0)
CRS = "EPSG:2154"
DOMAIN_M2 = N * N * CELL * CELL


def two_cones() -> Raster:
    """Two Gaussian hills on a plane tilted to the south, 80 x 80 cells of 25 m."""
    yy, xx = np.mgrid[0:N, 0:N]
    z = (
        100.0 * np.exp(-((xx - 25) ** 2 + (yy - 25) ** 2) / (2 * 12.0**2))
        + 90.0 * np.exp(-((xx - 58) ** 2 + (yy - 55) ** 2) / (2 * 10.0**2))
        + 0.05 * (N - yy)
    )
    return Raster(z, TRANSFORM, CRS, None)


def test_border_outlets(scratch: Path) -> None:
    catchments = find_catchments(
        two_cones(), 0.05, work=scratch, engine="numpy_d8", conditioning="fill"
    )
    assert list(catchments.columns) == [
        "site",
        "area",
        "x_outlet",
        "y_outlet",
        "strahler",
        "geometry",
    ]
    assert str(catchments.crs) == CRS
    assert len(catchments) >= 1
    assert (catchments.area >= 0.05 * 1e6).all()
    assert catchments.site.is_unique
    assert (catchments.strahler >= 1).all()
    # the outlets sit on the rim of the domain and their basins tile it
    for x, y in zip(catchments.x_outlet, catchments.y_outlet, strict=True):
        on_border = min(x - 1000.0, 3000.0 - y, x + CELL * N - 1000.0, y - 3000.0) <= CELL
        assert on_border
    # two basins share no ground, unless the one outlet drains the other and holds it whole
    for i, one in enumerate(catchments.geometry):
        for other in catchments.geometry.iloc[i + 1 :]:
            shared = one.intersection(other).area
            assert shared == 0.0 or shared == pytest.approx(min(one.area, other.area))
    from shapely.geometry import Point

    for geometry, x, y in zip(
        catchments.geometry, catchments.x_outlet, catchments.y_outlet, strict=True
    ):
        assert geometry.covers(Point(x, y))


def test_tile_outlets_keep_the_spacing(scratch: Path) -> None:
    catchments = find_catchments(
        two_cones(),
        0.05,
        outlets="tiles",
        tile_km=0.75,
        per_tile=1,
        spacing_km=0.5,
        max_outlets=10,
        work=scratch,
        engine="numpy_d8",
        conditioning="fill",
    )
    assert 2 <= len(catchments) <= 10
    assert (catchments.area >= 0.05 * 1e6).all()
    points = list(zip(catchments.x_outlet, catchments.y_outlet, strict=True))
    for i, (x, y) in enumerate(points):
        for x2, y2 in points[i + 1 :]:
            assert np.hypot(x - x2, y - y2) >= 0.5 * 1000.0


def test_headwater_choice(scratch: Path) -> None:
    target_km2 = 0.3
    catchments = find_catchments(
        two_cones(),
        0.05,
        outlets="tiles",
        tile_km=0.75,
        per_tile=1,
        spacing_km=0.5,
        max_outlets=10,
        headwater=True,
        max_strahler=3,
        target_km2=target_km2,
        tolerance=2.0,
        work=scratch,
        engine="numpy_d8",
        conditioning="fill",
    )
    assert len(catchments) >= 1
    assert (catchments.strahler <= 3).all()
    lower = target_km2 * 0.5 * 1e6  # min_ratio wins over 1 - tolerance
    upper = target_km2 * 3.0 * 1e6
    assert ((catchments.area >= lower) & (catchments.area <= upper)).all()
    geoms = list(catchments.geometry)
    for i, g in enumerate(geoms):
        for h in geoms[i + 1 :]:
            share = g.intersection(h).area / min(g.area, h.area)
            assert share <= 0.05 + 1e-9


def test_region_clip(scratch: Path) -> None:
    region = box(1000.0, 2000.0, 1600.0, 3000.0)
    catchments = find_catchments(
        two_cones(),
        0.05,
        region=region,
        outlets="tiles",
        tile_km=0.3,
        per_tile=2,
        spacing_km=0.2,
        max_outlets=20,
        work=scratch,
        engine="numpy_d8",
        conditioning="fill",
    )
    assert len(catchments) >= 1
    assert catchments.total_bounds[0] >= 1000.0 - CELL
    assert catchments.total_bounds[2] <= 1600.0 + CELL
    assert catchments.total_bounds[1] >= 2000.0 - CELL
    assert catchments.total_bounds[3] <= 3000.0 + CELL


def test_geopackage_and_figure(scratch: Path) -> None:
    catchments = find_catchments(
        two_cones(),
        0.05,
        outlets="tiles",
        tile_km=0.75,
        per_tile=1,
        spacing_km=0.5,
        max_outlets=10,
        work=scratch,
        engine="numpy_d8",
        conditioning="fill",
    )
    path = scratch / "watersheds.gpkg"
    catchments.to_file(path, layer="catchments")
    import geopandas as gpd

    again = gpd.read_file(path, layer="catchments")
    assert len(again) == len(catchments)
    assert list(again.columns) == list(catchments.columns)

    figure = scan_figure(catchments, two_cones())
    from matplotlib.figure import Figure

    assert isinstance(figure, Figure)
    figure.savefig(scratch / "scan.png")

    # the columns a sites table of hydromodpy.campaign reads: site, the outlet pair
    # in m, the area in m2 and the polygon (hydromodpy/campaign/sites.py)
    assert set(["site", "x_outlet", "y_outlet", "area"]) <= set(catchments.columns)


@pytest.mark.parametrize(
    ("kwargs", "error", "code"),
    [
        ({"min_area": 100.0}, TerrainError, "E1002"),  # larger than the domain
        ({"outlets": "nope"}, ConfigError, "E101"),
        ({"engine": "nope"}, ConfigError, "E101"),
    ],
)
def test_refusals(scratch: Path, kwargs: dict, error: type, code: str) -> None:
    options = {"work": scratch, "engine": "numpy_d8", "conditioning": "fill"}
    options.update(kwargs)
    min_area = options.pop("min_area", 0.05)
    with pytest.raises(error) as raised:
        find_catchments(two_cones(), min_area, **options)
    assert raised.value.code == code


def test_geographic_crs_refused(scratch: Path) -> None:
    dem = Raster(np.zeros((10, 10)), (1.0, 0.0, 0.0, 0.0, -1.0, 10.0), "EPSG:4326", None)
    with pytest.raises(DataError) as raised:
        find_catchments(dem, 0.05, work=scratch, engine="numpy_d8", conditioning="fill")
    assert raised.value.code == "E201"


def test_a_catchment_over_a_hole_of_the_dem_is_left_out(scratch: Path) -> None:
    whole = two_cones()
    options = {"work": scratch, "engine": "numpy_d8", "conditioning": "fill"}
    before = find_catchments(whole, 0.05, **options)
    holed = whole.values.copy()
    holed[38:44, 20:26] = -9999.0
    dem = Raster(holed, TRANSFORM, CRS, -9999.0)
    hole = box(1000.0 + 20 * CELL, 3000.0 - 44 * CELL, 1000.0 + 26 * CELL, 3000.0 - 38 * CELL)
    assert before.intersects(hole.buffer(-CELL)).any()
    with pytest.warns(UserWarning, match="without altitude"):
        after = find_catchments(dem, 0.05, **options)
    assert not after.intersects(hole.buffer(-CELL)).any()


def test_a_region_beside_the_dem_is_refused(scratch: Path) -> None:
    with pytest.raises(ConfigError, match="does not touch the DEM"):
        find_catchments(two_cones(), 0.05, region=box(9e4, 0, 9.1e4, 100), work=scratch)


def test_a_catchment_below_another_outlet_keeps_the_whole_area(scratch: Path) -> None:
    # one straight valley: every tile outlet drains the ones above it
    yy, xx = np.mgrid[0:N, 0:N]
    valley = Raster(np.abs(xx - 40) * 5.0 + (N - yy) * 1.0, TRANSFORM, CRS, None)
    catchments = find_catchments(
        valley, 0.05, outlets="tiles", tile_km=1.0, spacing_km=0.5, work=scratch,
        engine="numpy_d8", conditioning="fill",
    )  # fmt: skip
    largest, second = catchments.geometry.iloc[0], catchments.geometry.iloc[1]
    assert largest.covers(second.buffer(-1.0))
    assert catchments.area.iloc[0] > 0.9 * DOMAIN_M2
    assert np.allclose(catchments.area, catchments.geometry.area)


def test_two_outlets_snapped_to_one_cell_do_not_shift_the_others(scratch: Path) -> None:
    catchments = find_catchments(
        two_cones(), 0.05, outlets="tiles", tile_km=0.5, spacing_km=0.0, snap=600.0, work=scratch,
        engine="numpy_d8", conditioning="fill",
    )  # fmt: skip
    geoms = list(catchments.geometry)
    assert len(set(zip(catchments.x_outlet, catchments.y_outlet, strict=True))) == len(catchments)
    from shapely.geometry import Point

    for i, one in enumerate(geoms):
        assert one.covers(Point(catchments.x_outlet.iloc[i], catchments.y_outlet.iloc[i]))
        for other in geoms[i + 1 :]:
            shared = one.intersection(other).area
            assert shared == 0.0 or shared == pytest.approx(min(one.area, other.area))
