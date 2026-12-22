"""The result table of a campaign: one CRS for every catchment."""

from __future__ import annotations

from pathlib import Path

import geopandas as gpd
import pytest
from shapely import to_wkb
from shapely.geometry import Point, box

from hydromodpy.campaign.case import Case, Job
from hydromodpy.campaign.run import Campaign, frame_of


def campaign_of(sites: gpd.GeoDataFrame) -> Campaign:
    here = Path()
    jobs = [
        Job(row["site"], None, row, {}, Case(None), "", here / "r.json", here, here)
        for row in sites.to_dict("records")
    ]
    return Campaign("c", here, sites, jobs, None)


def test_the_catchments_of_the_runs_come_in_the_crs_of_the_sites():
    square = box(350_000, 6_790_000, 351_000, 6_791_000)  # Lambert 93
    points = gpd.GeoSeries([square.centroid, Point(0, 0)], crs="EPSG:2154").to_crs("EPSG:4326")
    sites = gpd.GeoDataFrame({"site": ["a", "b"]}, geometry=points)
    record = {"run": "a", "catchment": to_wkb(square, hex=True), "area": 1e6, "crs": "EPSG:2154"}
    table = frame_of(campaign_of(sites), {"a": record})
    assert table.crs == sites.crs
    assert table.geometry[0].contains(points[0])
    assert table.geometry[1] == points[1]  # not played yet: the place of the table
    assert table["catchment_area"][0] == pytest.approx(1e6)
