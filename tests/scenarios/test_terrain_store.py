"""A site built twice: the second reads its terrain rasters from the product store.

Whitebox runs in this process: run this file alone, never under xdist.
"""

from __future__ import annotations

import dataclasses

import numpy as np
import pytest

from hydromodpy.errors import StoreError
from hydromodpy.terrain import TERRAIN_ENGINES
from hydromodpy.terrain.delineate import build_site
from hydromodpy.terrain.dem import Raster
from hydromodpy.terrain.site import SiteOptions


def valley() -> Raster:
    rows, cols = np.mgrid[0:24, 0:20]
    z = 50.0 + np.abs(cols - 10) * 1.5 + (23 - rows) * 0.8
    z[8, 10] -= 4.0
    return Raster(
        z.astype(np.float32), (25.0, 0.0, 300000.0, 0.0, -25.0, 6800600.0), "EPSG:2154", -9999.0
    )


def same(a, b) -> bool:
    if isinstance(a, Raster):
        return (
            a.values.dtype == b.values.dtype
            and np.array_equal(a.values, b.values, equal_nan=True)
            and a.transform == b.transform
        )
    if isinstance(a, np.ndarray):
        return a.dtype == b.dtype and np.array_equal(a, b, equal_nan=True)
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(same(a[k], b[k]) for k in a)
    if hasattr(a, "equals_exact"):
        return a.equals_exact(b, 0.0)
    return a == b


@pytest.mark.parametrize("engine", ["whitebox_workflows", "numpy_d8"])
def test_a_stored_terrain_gives_the_site_of_a_fresh_run(scratch, engine):
    options = SiteOptions(terrain_engine=engine)
    work = scratch / "work"
    work.mkdir()
    fresh = build_site(options, valley(), TERRAIN_ENGINES[engine], work, store=scratch)
    stored = list((scratch / ".hmp" / "products").rglob("terrain.json"))
    assert len(stored) == 1
    again = build_site(options, valley(), TERRAIN_ENGINES[engine], work, store=scratch)
    for f in dataclasses.fields(fresh):
        assert same(getattr(fresh, f.name), getattr(again, f.name)), f.name


def test_a_truncated_product_is_refused(scratch):
    options = SiteOptions(terrain_engine="numpy_d8")
    work = scratch / "work"
    work.mkdir()
    build_site(options, valley(), TERRAIN_ENGINES["numpy_d8"], work, store=scratch)
    (tif,) = (scratch / ".hmp" / "products").rglob("dem_direc.tif")
    tif.write_bytes(tif.read_bytes()[:100])
    with pytest.raises(StoreError) as caught:
        build_site(options, valley(), TERRAIN_ENGINES["numpy_d8"], work, store=scratch)
    assert "delete the folder" in str(caught.value)


OUTLET = {
    "outlet": [300262.5, 6800012.5],
    "snap_window": 75.0,
    "buffer": "100 m",
    "terrain_engine": "numpy_d8",
}


@pytest.mark.parametrize(
    "changes",
    [
        {"name": "valley"},
        {"gauge": "J0000000"},
        {"buffer": "50 m"},
        {"streams": {"threshold": "0.01 km2"}},
    ],
)
def test_what_does_not_change_the_products_keeps_the_same_key(scratch, changes):
    engine = TERRAIN_ENGINES["numpy_d8"]
    work = scratch / "work"
    work.mkdir()
    for table in (OUTLET, {**OUTLET, **changes}):
        build_site(SiteOptions.model_validate(table), valley(), engine, work, store=scratch)
    assert len(list((scratch / ".hmp" / "products").rglob("terrain.json"))) == 1


def test_the_breach_limits_change_the_key_of_a_raw_dem_only(scratch):
    engine = TERRAIN_ENGINES["whitebox_workflows"]
    work = scratch / "work"
    work.mkdir()

    def keys_after(depth: float, state: str) -> int:
        options = SiteOptions(conditioning="capped_breach", breach={"max_depth": depth})
        build_site(options, valley(), engine, work, state, store=scratch)
        return len(list((scratch / ".hmp" / "products").rglob("terrain.json")))

    assert keys_after(1.0, "raw") == 1
    assert keys_after(2.0, "raw") == 2
    assert keys_after(1.0, "conditioned") == 3
    assert keys_after(2.0, "conditioned") == 3
