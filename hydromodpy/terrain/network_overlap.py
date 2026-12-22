"""How much of one line network lies along another, within a tolerance.

Each network is widened by the tolerance. The part of the reference inside the widened candidate
is matched, the rest of it is missing, and the part of the candidate outside the widened reference
is extra. The shares follow from the lengths, in metres. A line that runs beside the other within
the tolerance counts as matched even when it belongs to another valley: the downslope distances of
`terrain/network.py` see the divides, this comparison does not.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from hydromodpy.errors import TerrainError
from hydromodpy.terrain.streams import line_parts, network_in_crs

DEFAULT_TOLERANCE = 50.0  # m, the scale of a mapped stream against a 25 m or 50 m DEM


@dataclass(frozen=True)
class NetworkOverlap:
    """The lengths (m) and shares of two networks, and the lines they come from.

    A share is None when the network it divides by is empty.
    """

    reference_length: float
    candidate_length: float
    matched_reference_length: float
    matched_candidate_length: float
    missing_length: float
    extra_length: float
    reference_coverage: float | None
    candidate_match: float | None
    length_ratio: float | None
    f1: float | None
    hausdorff: float | None
    matched: Any  # GeoDataFrame, the reference inside the widened candidate
    missing: Any  # GeoDataFrame, the reference outside it
    extra: Any  # GeoDataFrame, the candidate outside the widened reference


def network_overlap(reference, candidate, tolerance: float = DEFAULT_TOLERANCE) -> NetworkOverlap:
    """Compare two GeoDataFrames of lines, in the projected system of the reference."""
    import geopandas as gpd
    import shapely

    if not tolerance >= 0.0:
        raise TerrainError(f"tolerance = {tolerance} m, give 0 or more", code="E1003")
    crs = reference.crs
    if crs is None or not crs.is_projected:
        raise TerrainError(
            f"the reference network is in {crs}, project it with to_crs first", code="E1003"
        )

    sides = [line_parts(network_in_crs(frame, crs).geometry) for frame in (reference, candidate)]
    unions = [shapely.union_all(lines) for lines in sides]
    widened = [union.buffer(tolerance) if tolerance else union for union in unions]
    matched = line_parts(line.intersection(widened[1]) for line in sides[0])
    missing = line_parts(line.difference(widened[1]) for line in sides[0])
    along = line_parts(line.intersection(widened[0]) for line in sides[1])
    extra = line_parts(line.difference(widened[0]) for line in sides[1])

    total, drawn, kept, lost, inside, outside = (
        float(sum(line.length for line in lines))
        for lines in (*sides, matched, missing, along, extra)
    )
    coverage, match = _share(kept, total), _share(inside, drawn)
    f1 = None
    if coverage is not None and match is not None:
        f1 = 2.0 * coverage * match / (coverage + match) if coverage + match > 0.0 else 0.0
    return NetworkOverlap(
        reference_length=total,
        candidate_length=drawn,
        matched_reference_length=kept,
        matched_candidate_length=inside,
        missing_length=lost,
        extra_length=outside,
        reference_coverage=coverage,
        candidate_match=match,
        length_ratio=_share(drawn, total),
        f1=f1,
        hausdorff=float(unions[0].hausdorff_distance(unions[1])) if all(sides) else None,
        matched=gpd.GeoDataFrame(geometry=matched, crs=crs),
        missing=gpd.GeoDataFrame(geometry=missing, crs=crs),
        extra=gpd.GeoDataFrame(geometry=extra, crs=crs),
    )


def _share(part: float, whole: float) -> float | None:
    return part / whole if whole > 0.0 else None
