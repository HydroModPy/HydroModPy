"""Two line networks compared within a tolerance, against the lengths the v2 gives."""

from __future__ import annotations

import geopandas as gpd
import pytest
from shapely.geometry import GeometryCollection, LineString, MultiLineString, Point

from hydromodpy.errors import TerrainError
from hydromodpy.terrain.network_overlap import network_overlap

KM = LineString([(0, 0), (1000, 0)])

# candidate, tolerance (m), what the v2 gives
CASES = {
    "exact match": ([KM], 25.0, dict(candidate_length=1000.0, extra_length=0.0, f1=1.0)),
    "missing and extra": (
        [LineString([(0, 0), (700, 0)]), LineString([(1000, 100), (1300, 100)])],
        0.0,
        dict(
            matched_reference_length=700.0,
            matched_candidate_length=700.0,
            extra_length=300.0,
            reference_coverage=0.7,
            candidate_match=0.7,
            length_ratio=1.0,
            f1=0.7,
        ),
    ),
    "tolerance extends the ends": (
        [LineString([(0, 0), (700, 0)])],
        50.0,
        dict(matched_reference_length=750.0, hausdorff=300.0),
    ),
    "disjoint": ([LineString([(0, 500), (1000, 500)])], 10.0, dict(f1=0.0, hausdorff=500.0)),
    "collections and points": (
        [
            MultiLineString([[(0, 0), (400, 0)], [(400, 0), (1000, 0)]]),
            GeometryCollection([Point(5, 5), LineString([(0, 50), (100, 50)])]),
            Point(0, 0),
        ],
        10.0,
        dict(matched_reference_length=1000.0, extra_length=100.0),
    ),
    "empty candidate": (
        [],
        10.0,
        dict(matched_reference_length=0.0, candidate_match=None, f1=None, hausdorff=None),
    ),
}


def _lines(lines: list, crs: str = "EPSG:2154") -> gpd.GeoDataFrame:
    return gpd.GeoDataFrame(geometry=lines, crs=crs)


@pytest.mark.parametrize(("candidate", "tolerance", "expected"), CASES.values(), ids=list(CASES))
def test_the_lengths_and_shares_are_those_of_the_v2(candidate, tolerance, expected) -> None:
    found = network_overlap(_lines([KM]), _lines(candidate), tolerance)
    assert found.matched_reference_length + found.missing_length == pytest.approx(1000.0)
    assert found.matched_candidate_length + found.extra_length == pytest.approx(
        found.candidate_length
    )
    assert found.missing.length.sum() == pytest.approx(found.missing_length)
    for name, value in expected.items():
        assert getattr(found, name) == (None if value is None else pytest.approx(value)), name


def test_the_candidate_is_brought_to_the_system_of_the_reference() -> None:
    line = LineString([(350_000, 6_800_000), (351_000, 6_800_000)])
    found = network_overlap(_lines([line]), _lines([line]).to_crs("EPSG:4326"), 1.0)
    assert found.f1 == pytest.approx(1.0)
    assert found.candidate_length == pytest.approx(1000.0, abs=0.1)


@pytest.mark.parametrize(
    ("crs", "tolerance", "said"),
    [("EPSG:2154", -1.0, "give 0 or more"), ("EPSG:4326", 1.0, "project it")],
    ids=["negative tolerance", "degrees"],
)
def test_refusals(crs, tolerance, said) -> None:
    with pytest.raises(TerrainError, match=said):
        network_overlap(_lines([KM], crs), _lines([KM]), tolerance)
