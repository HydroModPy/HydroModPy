"""A mask file replaces the watershed: every source is asked over its polygon and its box."""

from __future__ import annotations

from types import SimpleNamespace

import geopandas as gpd
import numpy as np
import pytest
from pydantic import BaseModel
from shapely.geometry import Polygon, box

from hydromodpy.call import Call
from hydromodpy.data.hydrography import HydrographyData
from hydromodpy.data.masks import read_mask
from hydromodpy.data.source import Loaded, Request, over_mask, source
from hydromodpy.errors import DataError
from hydromodpy.pipeline.data import _load_variable, _request_of

TRIANGLE = Polygon([(350_000, 6_800_000), (352_000, 6_800_000), (350_000, 6_803_000)])


def mask_file(scratch, crs="EPSG:2154"):
    path = scratch / "mask.gpkg"
    gpd.GeoDataFrame(geometry=[TRIANGLE], crs="EPSG:2154").to_crs(crs).to_file(path)
    return path


@pytest.mark.parametrize("crs", ["EPSG:2154", "EPSG:4326"])
def test_the_request_takes_the_polygon_and_the_box_in_its_own_crs(scratch, crs):
    asked = Request("geology", scratch, bbox=(0.0, 0.0, 1.0, 1.0), crs="EPSG:2154")
    over = over_mask(asked, mask_file(scratch, crs), Call.local(scratch))
    assert over.crs == "EPSG:2154"
    # a reprojection there and back moves a vertex by less than a millimetre
    np.testing.assert_allclose(over.bbox, TRIANGLE.bounds, atol=1e-3)
    assert over.mask.area == pytest.approx(3.0e6, rel=1e-6)


def test_a_mask_without_a_crs_is_refused(scratch):
    path = scratch / "naive.shp"
    gpd.GeoDataFrame(geometry=[TRIANGLE]).to_file(path)
    with pytest.raises(DataError, match="declares no CRS") as error:
        read_mask(path)
    assert error.value.code == "E201"


def test_every_source_that_declares_a_mask_is_asked_over_it(scratch):
    class Spec(BaseModel):
        source: str = "toy"
        mask_path: str | None = None
        station_ids: list[str] | None = None

    seen = []

    @source("geology", "toy")
    def toy(spec, request, call):
        seen.append(request)
        return Loaded("geology")

    site = Request(
        "geology", scratch, bbox=(0.0, 0.0, 9.0, 9.0), crs="EPSG:2154", mask=box(0, 0, 9, 9)
    )
    section = SimpleNamespace(
        sources=[Spec(), Spec(mask_path=str(mask_file(scratch))), Spec(station_ids=["S1"])]
    )
    _load_variable("geology", section, site, Call.local(scratch), {"geology_toy": toy})
    watershed, masked, named = seen
    assert watershed.bbox == (0.0, 0.0, 9.0, 9.0)
    assert masked.bbox == TRIANGLE.bounds and masked.mask.equals(TRIANGLE)
    # a station named by its id is read wherever it lies
    assert named.bbox is None and named.mask is None


def test_the_mask_of_a_section_serves_all_its_sources(scratch):
    section = HydrographyData(
        sources=[{"source": "file", "path": "network.gpkg"}], mask_path=mask_file(scratch)
    )
    site = SimpleNamespace(
        bounds=(0.0, 0.0, 9.0, 9.0), crs="EPSG:2154", polygons={"watershed": box(0, 0, 9, 9)}
    )
    request = _request_of("hydrography", section, site, Call.local(scratch), None, None)
    assert request.mask.equals(TRIANGLE) and request.bbox == TRIANGLE.bounds


def test_a_service_asked_for_named_stations_takes_no_box_from_the_mask(scratch):
    class Spec(BaseModel):
        source: str = "toy"
        mask_path: str | None = None
        station_ids: list[str] | None = None

    seen = []

    @source("hydrometry", "toy", selectors=("extent", "station_ids"))
    def toy(spec, request, call):
        seen.append(request)
        return Loaded("hydrometry")

    request = Request("hydrometry", scratch / "h", crs="EPSG:2154")
    spec = Spec(mask_path=str(mask_file(scratch)), station_ids=["J0"])
    toy(spec, request, Call.local(scratch))
    assert seen[0].bbox is None
