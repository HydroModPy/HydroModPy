"""The ground step of a run: the corrections of the DEM the project declares.

The ground is the DEM plus the corrections of `[site]`, in the order the routing
needs them. `[site.crossings]` notches the embankments of roads, railways and
bridges where they cross the channel tree: the notch needs a channel to follow, so it runs
after a first delineation and the site is delineated again on the notched ground when it
lowered pixels. `[site.bed]` then fits the channel bed of that
ground on the final channel tree, so the bed never rises downstream. The model top and the
SFR bed read the regularized ground; the routing, the catchment and the mesh keep the
notched one. Both corrections work on the whole DEM the engine routed, the grid of the
channel, because the catchment is only a window of it.

`[site] lakes = true` reads the lake polygons of [data.lake_geometry], which both
corrections leave alone.

With neither table the step returns the site as it is: same arrays, no report.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

import numpy as np

from hydromodpy.call import Call
from hydromodpy.data.source import Loaded
from hydromodpy.errors import ConfigError
from hydromodpy.pipeline.site import project_file, site_on, with_polygon_file
from hydromodpy.terrain.bed import (
    BedReport,
    barriers_of,
    bed_document,
    regularize_bed,
    window_channel,
)
from hydromodpy.terrain.corrections import (
    Crossings,
    NotchReport,
    close_notch,
    first_pass_channel,
    lake_polygons,
    notch,
    read_crossings,
    read_lake_file,
    report_document,
)
from hydromodpy.terrain.dem import Raster, Site
from hydromodpy.terrain.site import Lakes, SiteOptions
from hydromodpy.terrain.streams import ACCUMULATION, active_channel


# %% crossings and lakes
@dataclass(frozen=True)
class Ground:
    """What the ground step leaves.

    Parameters
    ----------
    site : Site
        Site, delineated again when the notch lowered pixels.
    bed : Raster | None, optional
        Regularized bed on the routed grid, None without `[site.bed]`.
    notch_report : NotchReport | None, optional
        What the notch did, None when it did not run.
    bed_report : BedReport | None, optional
        What the bed regularization did, None when it did not run.
    """

    site: Site
    bed: Raster | None = None
    notch_report: NotchReport | None = None
    bed_report: BedReport | None = None


def crossings_of(site: SiteOptions, loaded: dict[str, Loaded], ground: Site, call: Call):
    """Give the crossings in the CRS of the site.

    The frame is the one the data step loaded, else the declared `site.crossings.path`.

    Parameters
    ----------
    site : SiteOptions
        Section `[site]`. From `Prepared.project`.
    loaded : dict[str, Loaded]
        Data of the run by kind, from `pipeline.data.data_of`.
    ground : Site
        Site whose CRS the frame takes. Set in `pipeline.ground.ground_of`.
    call : Call
        Project folder and bounds of the run. From `Prepared.call`.

    Returns
    -------
    GeoDataFrame
        Crossings frame, None when neither exists or the loaded layer holds no crossing.
    """
    item = loaded.get("crossings")
    if item is not None and item.features is not None:
        frame = item.features
        if frame.empty:
            return None
        return frame if str(frame.crs) == str(ground.crs) else frame.to_crs(ground.crs)
    if site.crossings is not None and site.crossings.path is not None:
        path = project_file(site.crossings.path, call, "site.crossings.path")
        return read_crossings(path, ground.crs)
    if site.crossings is not None:
        return read_crossings(None, ground.crs)  # refuses, and names the two ways to give one
    return None


def lakes_of(site: SiteOptions, loaded: dict[str, Loaded], ground: Site, call: Call) -> list:
    """The lake polygons `site.lakes` declares, empty when it is off.

    The file of `site.lakes.path` when it is given, else the [data.lake_geometry] the data
    step loaded; `lakes = true` with neither is refused.

    Parameters
    ----------
    site : SiteOptions
        Section `[site]`. From `Prepared.project`.
    loaded : dict[str, Loaded]
        Data of the run by kind, from `pipeline.data.data_of`.
    ground : Site
        Site whose CRS the polygons take. Set in `pipeline.ground._notch_ground` or
        `pipeline.ground.ground_of`.
    call : Call
        Project folder and bounds of the run. From `Prepared.call`.

    Returns
    -------
    list
        Lake polygons, empty when `site.lakes` is off.

    Raises
    ------
    ConfigError
        When `site.lakes` is on and neither a file nor loaded polygons exist.
    """
    if not site.lakes:
        return []
    path = site.lakes.path if isinstance(site.lakes, Lakes) else None
    if path is not None:
        return lake_polygons(
            read_lake_file(project_file(path, call, "site.lakes.path"), ground.crs), None
        )
    item = loaded.get("lake_geometry")
    if item is None or item.features is None or item.features.empty:
        raise ConfigError(
            "site.lakes = true reads the lake polygons of [data.lake_geometry], and the run "
            "loaded none. Add [data.lake_geometry] sources, give site.lakes.path, or set "
            "lakes = false",
            code="E102",
        )
    return lake_polygons(item.features, ground.crs)


# %% the corrections
def _first_pass_channel(ground: Site):
    """The channel of the first delineation, read by the notch.

    Parameters
    ----------
    ground : Site
        Site of the first delineation. Set in `pipeline.ground._notch_ground`.

    Returns
    -------
    Channel
        Channel that the notch follows, from `terrain.corrections.first_pass_channel`.
    """
    area_km2 = float(ground.metadata.get("catch_area") or 0.0)
    return first_pass_channel(
        active_channel(ground),
        ground.pointer,
        ground.rasters[ACCUMULATION],
        ground.network,
        area_km2,
    )


def _notch_ground(
    site: SiteOptions, loaded: dict[str, Loaded], ground: Site, call: Call, crossings
) -> tuple[Site, np.ndarray | None, NotchReport | None]:
    """Notch the ground at the crossings of `[site.crossings]`.

    The site is delineated again on the notched ground when pixels were lowered.

    Parameters
    ----------
    site : SiteOptions
        Section `[site]`. From `Prepared.project`.
    loaded : dict[str, Loaded]
        Data of the run by kind, from `pipeline.data.data_of`.
    ground : Site
        Site before the notch. Set in `pipeline.ground.ground_of`.
    call : Call
        Project folder and bounds of the run. From `Prepared.call`.
    crossings : GeoDataFrame
        Crossings frame, None when there is none. From `pipeline.ground.crossings_of`.

    Returns
    -------
    site : Site
        Site, delineated again when pixels were lowered.
    footprint : np.ndarray | None
        Mask of the lowered pixels, None when the notch did not run.
    report : NotchReport | None
        Report of the notch, None when it did not run.
    """
    if site.crossings is None or crossings is None:
        return ground, None, None
    lakes = lakes_of(site, loaded, ground, call)
    notched, footprint, report = notch(
        ground.routed, crossings, _first_pass_channel(ground), site.crossings, lakes
    )
    if report.pixels_lowered > 0:
        state = ground.metadata.get("dem_state", "raw")
        ground = site_on(with_polygon_file(site, call), notched, state, call)
        report = close_notch(report, float(ground.metadata.get("catch_area") or 0.0))
    return ground, footprint, report


def _regularize_bed(
    site: SiteOptions,
    ground: Site,
    footprint: np.ndarray | None,
    crossings,
    lakes: list,
) -> tuple[Raster, BedReport]:
    """The bed of `[site.bed]` fitted on the final channel tree.

    The tree is the active network, kept inside the domain widened by the window margin.
    The notch footprint enters as gaps, the declared weirs and dams as cuts.

    Parameters
    ----------
    site : SiteOptions
        Section `[site]`. From `Prepared.project`.
    ground : Site
        Site after the notch. Set in `pipeline.ground.ground_of`.
    footprint : np.ndarray | None
        Mask of the pixels the notch lowered, read as gaps, None when the notch did not run. From
        `pipeline.ground._notch_ground`.
    crossings : GeoDataFrame
        Crossings frame, whose weirs and dams are cuts, None when there is none. From
        `pipeline.ground.crossings_of`.
    lakes : list
        Lake polygons, which the fit leaves alone. From `pipeline.ground.lakes_of`.

    Returns
    -------
    bed : Raster
        Regularized bed on the routed grid.
    report : BedReport
        Report of the regularization.
    """
    stream = active_channel(ground)
    channel = window_channel(
        np.asarray(stream.values) > 0, stream.transform, ground.bounds, site.bed.window_margin
    )
    barriers = barriers_of(crossings) if crossings is not None else ()
    snap_radius = float((site.crossings or Crossings()).snap_radius)
    return regularize_bed(
        replace(ground.routed, values=ground.routed.values.astype(float)),
        ground.pointer,
        channel,
        site.bed,
        barriers,
        lakes,
        gap=footprint,
        snap_radius=snap_radius,
    )


# %% the ground step
def ground_of(config, call: Call, site: Site, loaded: dict[str, Loaded]) -> Ground:
    """The ground of the run: the site after the declared corrections, the bed, the reports.

    `loaded` is what the data step loaded (the crossings frame comes from it when the
    project declares a `[data.crossings]`, the lake polygons when it declares
    `[data.lake_geometry]`). Nothing runs when neither correction is declared.

    Parameters
    ----------
    config : ProjectBase
        Project, read for `[site]`. From `Prepared.project`.
    call : Call
        Project folder and bounds of the run. From `Prepared.call`.
    site : Site
        Site before the corrections. From `Prepared.site`.
    loaded : dict[str, Loaded]
        Data of the run by kind, for the crossings and the lake polygons, from
        `pipeline.data.data_of`.

    Returns
    -------
    Ground
        Site, bed and reports, the site as it is without any correction.
    """
    options = config.site
    if options.crossings is None and options.bed is None:
        return Ground(site=site)
    crossings = crossings_of(options, loaded, site, call)
    site, footprint, notch_report = _notch_ground(options, loaded, site, call, crossings)
    bed, bed_report = None, None
    if options.bed is not None:
        lakes = lakes_of(options, loaded, site, call)
        bed, bed_report = _regularize_bed(options, site, footprint, crossings, lakes)
    return Ground(site=site, bed=bed, notch_report=notch_report, bed_report=bed_report)


def ground_reports(ground: Ground) -> dict[str, dict]:
    """What each correction did to the ground, for the provenance of the run; empty when none ran.

    Parameters
    ----------
    ground : Ground
        Result of the ground step. From `Prepared.ground`.

    Returns
    -------
    dict[str, dict]
        Report of each correction that ran, by name, empty when none ran.
    """
    reports = {}
    if ground.notch_report is not None:
        reports["crossings"] = report_document(ground.notch_report)
    if ground.bed_report is not None:
        reports["bed"] = bed_document(ground.bed_report)
    return reports
