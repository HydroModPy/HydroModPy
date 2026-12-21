"""The ground step of a run: the corrections of the DEM the project declares.

The ground is the DEM plus the corrections of `[geographic]`, in the order the routing
needs them. `[geographic.crossings]` notches the embankments of roads, railways and
bridges where they cross the channel tree: the notch needs a channel to follow, so it runs
after a first delineation and the site is delineated again on the notched ground when it
lowered pixels. `[geographic.bed_regularization]` then fits the channel bed of that
ground on the final channel tree, so the bed never rises downstream. The model top and the
SFR bed read the regularized ground; the routing, the catchment and the mesh keep the
notched one. Both corrections work on the whole DEM the engine routed, the grid of the
channel, because the catchment is only a window of it.

`[geographic.enforce_lakes]` reads the lake polygons both corrections leave alone.

With every switch off the step returns the site as it is: same arrays, no report.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path

import numpy as np

from hydromodpy.call import Call
from hydromodpy.data.source import Loaded
from hydromodpy.io import write_document
from hydromodpy.pipeline.site import project_file, site_on, with_polygon_file
from hydromodpy.terrain.bed import (
    BedReport,
    barriers_of,
    bed_document,
    regularize_bed,
    window_channel,
)
from hydromodpy.terrain.corrections import (
    NotchReport,
    close_notch,
    first_pass_channel,
    notch,
    read_crossings,
    read_lakes,
    report_document,
)
from hydromodpy.terrain.dem import Raster, Site
from hydromodpy.terrain.site import GeographicOptions
from hydromodpy.terrain.streams import ACCUMULATION, active_channel

CROSSINGS_REPORT_NAME = "dem_ground_crossings.json"
"""What the notch did at each crossing, in the run folder."""

BED_REPORT_NAME = "dem_ground_bed.json"
"""How far the fit moved the bed, in the run folder."""

CROSSINGS_SCHEMA = "hydromodpy.dem_ground_crossings"
BED_SCHEMA = "hydromodpy.dem_ground_bed"
DOCUMENT_VERSION = "1"


@dataclass(frozen=True)
class Ground:
    """What the ground step leaves: the site (delineated again when the notch lowered
    pixels), the regularized bed on the routed grid when `[geographic.bed_regularization]`
    is on, and the two reports."""

    site: Site
    bed: Raster | None = None
    notch_report: NotchReport | None = None
    bed_report: BedReport | None = None


def crossings_of(geographic: GeographicOptions, loaded: dict[str, Loaded], site: Site, call: Call):
    """The crossings frame in the CRS of the site: the one the data step loaded, else the
    declared `geographic.crossings.path`. None when neither exists, or when the loaded
    layer holds no crossing."""
    item = loaded.get("crossings")
    if item is not None and item.features is not None:
        frame = item.features
        if frame.empty:
            return None
        return frame if str(frame.crs) == str(site.crs) else frame.to_crs(site.crs)
    if geographic.crossings.path is not None:
        path = project_file(geographic.crossings.path, call, "geographic.crossings.path")
        return read_crossings(path, site.crs)
    if geographic.crossings.enabled:
        return read_crossings(None, site.crs)  # refuses, and names the two ways to give one
    return None


def lakes_of(geographic: GeographicOptions, site: Site, call: Call) -> list:
    """The lake polygons of `[geographic.enforce_lakes]`, empty when it is off."""
    if not geographic.enforce_lakes.enabled:
        return []
    path = geographic.enforce_lakes.lake_geometry_path
    if path is not None:
        path = project_file(path, call, "geographic.enforce_lakes.lake_geometry_path")
    return read_lakes(path, site.crs)


def _first_pass_channel(site: Site):
    """The channel of the first delineation, read by the notch."""
    area_km2 = float(site.metadata.get("catch_area") or 0.0)
    return first_pass_channel(
        active_channel(site), site.pointer, site.rasters[ACCUMULATION], site.network, area_km2
    )


def _notch_ground(
    geographic: GeographicOptions, site: Site, call: Call, crossings
) -> tuple[Site, np.ndarray | None, NotchReport | None]:
    """The notch of `[geographic.crossings]`: the site delineated again on the notched
    ground when pixels were lowered, the mask of these pixels, and the report."""
    if not geographic.crossings.enabled or crossings is None:
        return site, None, None
    lakes = lakes_of(geographic, site, call)
    notched, footprint, report = notch(
        site.routed, crossings, _first_pass_channel(site), geographic.crossings, lakes
    )
    if report.pixels_lowered > 0:
        state = site.metadata.get("dem_state", "raw")
        site = site_on(with_polygon_file(geographic, call), notched, state, call)
        report = close_notch(report, float(site.metadata.get("catch_area") or 0.0))
    return site, footprint, report


def _regularize_bed(
    geographic: GeographicOptions,
    site: Site,
    footprint: np.ndarray | None,
    crossings,
    lakes: list,
) -> tuple[Raster, BedReport]:
    """The bed of `[geographic.bed_regularization]` fitted on the final channel tree.

    The tree is the active network, kept inside the domain widened by the window margin.
    The notch footprint enters as gaps, the declared weirs and dams as cuts.
    """
    stream = active_channel(site)
    channel = window_channel(np.asarray(stream.values) > 0, stream.transform, site.bounds)
    barriers = barriers_of(crossings) if crossings is not None else ()
    return regularize_bed(
        replace(site.routed, values=site.routed.values.astype(float)),
        site.pointer,
        channel,
        geographic.bed_regularization,
        barriers,
        lakes,
        gap=footprint,
        snap_radius=float(geographic.crossings.snap_radius),
    )


def ground_of(config, call: Call, site: Site, loaded: dict[str, Loaded]) -> Ground:
    """The ground of the run: the site after the declared corrections, the bed, the reports.

    `loaded` is what the data step loaded (the crossings frame comes from it when the
    project declares a `[[data.crossings.sources]]`). Nothing runs when both switches
    are off.
    """
    geographic = config.geographic
    if not (geographic.crossings.enabled or geographic.bed_regularization.enabled):
        return Ground(site=site)
    crossings = crossings_of(geographic, loaded, site, call)
    site, footprint, notch_report = _notch_ground(geographic, site, call, crossings)
    bed, bed_report = None, None
    if geographic.bed_regularization.enabled:
        lakes = lakes_of(geographic, site, call)
        bed, bed_report = _regularize_bed(geographic, site, footprint, crossings, lakes)
    return Ground(site=site, bed=bed, notch_report=notch_report, bed_report=bed_report)


def write_reports(folder: Path, ground: Ground) -> None:
    """Write in the run folder what each correction did; nothing when none ran."""
    if ground.notch_report is not None:
        document = report_document(ground.notch_report)
        write_document(folder / CROSSINGS_REPORT_NAME, document, CROSSINGS_SCHEMA, DOCUMENT_VERSION)
    if ground.bed_report is not None:
        document = bed_document(ground.bed_report)
        write_document(folder / BED_REPORT_NAME, document, BED_SCHEMA, DOCUMENT_VERSION)
