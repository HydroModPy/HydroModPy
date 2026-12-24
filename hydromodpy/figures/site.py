"""What is known of a site before any simulation: its maps, its records, its stations.

    from hydromodpy.figures import site as site_figures
    fig = site_figures.site_map(site, data, show="geology")   # a matplotlib Figure
    table = site_figures.stations(site, data)                # a DataFrame

`site` is the `Site` of a project (`terrain.dem.Site`) and `data` the dict of loaded
sources a prepare run holds (`prepared.step.loaded`, one `data.source.Loaded` per
variable). Nothing here solves. A figure whose data is absent raises `DisplayError`, so
the caller (a script or the report of a prepared run) can say what it lacks.
"""

from __future__ import annotations

import textwrap
from collections.abc import Callable
from functools import partial
from typing import Annotated, Any, Literal

import numpy as np
import pandas as pd
from matplotlib.axes import Axes
from matplotlib.colors import BoundaryNorm, ListedColormap
from matplotlib.figure import Figure
from matplotlib.patches import Patch, PathPatch, Rectangle
from matplotlib.path import Path

from hydromodpy.data.geology import GeologyLoaded, classes_of
from hydromodpy.data.source import Loaded, Record
from hydromodpy.errors import DisplayError, HmpError, nearest
from hydromodpy.figure_style import SiteFigures
from hydromodpy.runs.run import Run
from hydromodpy.terrain.dem import Site

from . import theme
from .backdrop import backdrop_of, lines_on, overlay, shade_of
from .maps import draw_cells
from .quantities import MM_PER_DAY, colour_map, norm_of, shown, written_unit
from .timeseries import DAY_S, SCORES, catchment_recharge, time_bounds_of

Show = Annotated[Literal["relief", "geology", "streams"], "what the map shows"]
Data = Annotated[dict[str, Loaded], "the loaded sources, `prepared.step.loaded`"]
Variable = Annotated[
    str, "the record variable to draw: discharge, groundwater_level, flow_state, water_quality, ..."
]


Shown = Annotated[SiteFigures, "what the figures of a site show, [figures.site]"]


# -- the maps ---------------------------------------------------------------------------------


def site_map(
    site: Site,
    data: Data,
    *,
    show: Show = "relief",
    width: theme.Width = "double",
    style: theme.Look = theme.Style(),
    options: Shown = SiteFigures(),
) -> Figure:
    """One map of the site: the DEM with its shade, the geology, or the hydrography.

    Every map carries the catchment outline, the mapped streams, the stations by kind,
    the outlet and a scale bar, and a small locator of the region when the site was cut
    from a larger DEM (`site.routed`).

    Parameters
    ----------
    site : Site
        Site of the project.
    data : Data
        Loaded sources of a prepare run, by variable.
    show : Show, optional
        What the map shows, "relief", "geology" or "streams".
    width : theme.Width, optional
        Width on the page, 85, 120 or 180 mm.
    style : theme.Look, optional
        Look shared by every figure, from `[figures.style]`.
    options : Shown, optional
        What the figures of a site show, from `[figures.site]`.

    Returns
    -------
    Figure
        One map of the site.

    Raises
    ------
    DisplayError
        When the map is unknown or its data is absent.
    """
    if show not in SHOWS:
        raise DisplayError(f"no map {show!r}{nearest(show, SHOWS)}", code="E701")
    fig, axes = theme.new_figure(width, 1.0, style=style)
    _map_on(axes[0, 0], site, data, show, options.smallest_unit)
    _locator(axes[0, 0], site, options.locator_below)
    theme.fit_the_map(fig)
    return fig


def site_card(
    site: Site,
    data: Data,
    *,
    width: theme.Width = "double",
    style: theme.Look = theme.Style(),
    options: Shown = SiteFigures(),
) -> Figure:
    """The card of the catchment: the relief map beside its table of numbers.

    The table gets the height its rows need whatever the shape of the domain: beside the map
    when the catchment is as tall as wide, under it when the map is wide.

    Parameters
    ----------
    site : Site
        Site of the project.
    data : Data
        Loaded sources of a prepare run, by variable.
    width : theme.Width, optional
        Width on the page, 85, 120 or 180 mm.
    style : theme.Look, optional
        Look shared by every figure, from `[figures.style]`.
    options : Shown, optional
        What the figures of a site show, from `[figures.site]`.

    Returns
    -------
    Figure
        Relief map with the table of numbers of the catchment.
    """
    _refuse_no_ground(site)
    rows = _card_rows(site, data, options)
    left, bottom, right, top = site.bounds
    fig, map_ax, card_ax, fitted = _card_figure(
        width, _n_lines(rows), (top - bottom) / (right - left), style
    )
    _map_on(map_ax, site, data, "relief", options.smallest_unit)
    _card_on(card_ax, rows, site.name)
    if fitted:
        theme.fit_the_map(fig)
    return fig


def _map_on(ax: Axes, site: Site, data: Data, show: str, smallest_unit: float) -> None:
    """The base layer of `show`, then what every map carries.

    Parameters
    ----------
    ax : Axes
        Axes of the map, from `figures.theme.new_figure`.
    site : Site
        Site of the project.
    data : Data
        Loaded sources of a prepare run, by variable.
    show : str
        Base layer, "relief", "geology" or "streams".
    smallest_unit : float
        Share of the catchment below which a geological unit is grouped into Other, from
        `[figures.site]`.

    Raises
    ------
    DisplayError
        When there is no stream or no geology to draw.
    """
    if show == "relief":
        _refuse_no_ground(site)
        ramp = colour_map("relief", theme.style_of(ax).ramps)
        drawn = _raster_on(ax, site.dem, site.transform, ramp)
        _shade_on(ax, site.dem, site.transform)
        theme.colour_bar(ax, drawn, shown("ground_altitude").title)
        theme.title(ax, "Relief")
    elif show == "geology":
        _geology_on(ax, site, data, smallest_unit)
        theme.title(ax, "Geology")
    else:
        if _streams_of(site, data) is None:
            raise DisplayError(
                "no stream to draw: add a [data.hydrography] source, or let [site] draw the network "
                "of the DEM",
                code="E700",
            )
        if not site.without_ground:
            _shade_on(ax, site.dem, site.transform, grey=True)
        theme.title(ax, "Hydrography")
    _common_on(ax, site, data)


def _refuse_no_ground(site: Site) -> None:
    """Refuse to draw the relief of a rectangle loaded without a DEM.

    Parameters
    ----------
    site : Site
        Site to draw.

    Raises
    ------
    DisplayError
        When the site has no altitude.
    """
    if site.without_ground:
        raise DisplayError("the site has no DEM: add [data.dem] to draw its relief", code="E700")


def _common_on(ax: Axes, site: Site, data: Data) -> None:
    """The outline, the mapped streams, the stations by kind, the outlet, the scale bar.

    Parameters
    ----------
    ax : Axes
        Axes of the map, from `figures.theme.new_figure`.
    site : Site
        Site of the project.
    data : Data
        Loaded sources of a prepare run, by variable.
    """
    style = theme.style_of(ax)
    left, bottom, right, top = site.bounds
    ax.set_xlim(left, right)
    ax.set_ylim(bottom, top)
    outline = site.polygons.get("watershed") or site.outline
    if outline is not None:
        lines_on(ax, outline.boundary, style.colours.outline, 2.5 * style.line_width)
    streams = _streams_of(site, data)
    if streams is not None:
        lines_on(
            ax,
            streams.geometry.union_all(),
            style.colours.streams,
            1.6 * style.line_width,
            halo=True,
        )
    kinds = [k for k in STATION_KINDS if any(_xy_in(site, r) for r in _records_of(data, k))]
    for (kind, marker, label), colour in zip(
        [(k, *STATION_KINDS[k]) for k in kinds], theme.colours(len(kinds), style), strict=True
    ):
        points = [p for r in _records_of(data, kind) if (p := _xy_in(site, r)) is not None]
        if points:
            ax.plot(
                *np.asarray(points).T,
                marker,
                color=colour,
                markersize=5,
                markeredgecolor=style.colours.ink,
                markeredgewidth=style.line_width,
                linestyle="none",
                label=label,
                zorder=12,
            )
    if site.outlet is not None:
        ax.plot(
            *site.outlet,
            "v",
            color=style.colours.outlet,
            markersize=6,
            markeredgecolor=style.colours.ink,
            markeredgewidth=style.line_width,
            zorder=12,
            label="Outlet",
        )
    if kinds or site.outlet is not None:
        theme.legend(ax, loc="upper right")
    theme.map_frame(ax)
    theme.scale_bar(ax)


def _raster_on(
    ax: Axes, values: np.ndarray, transform: tuple, cmap: Any, *, interpolation: str = "bilinear"
) -> Any:
    """A raster at its own resolution, NaN left in the no-data colour of the map.

    Parameters
    ----------
    ax : Axes
        Axes of the map. From `figures.site._card_figure` or `figures.theme.new_figure`.
    values : np.ndarray
        Pixels, (rows, columns), NaN where there is no data. From `Site.dem` or set in
        `figures.site._geology_on`.
    transform : tuple
        Affine transform in rasterio order (a, b, c, d, e, f). From `Site.transform` or set in
        `figures.site._geology_on`.
    cmap : Any
        Colour map. From `figures.quantities.colour_map` or set in `figures.site._geology_on`.
    interpolation : str, optional
        Interpolation passed to `Axes.imshow`.

    Returns
    -------
    Any
        Image drawn, to which the colour bar is attached.
    """
    style = theme.style_of(ax)
    a, _, c, _, e, f = transform
    rows, cols = values.shape
    ax.set_facecolor(style.colours.paper)
    return ax.imshow(
        np.where(np.isfinite(values), values, np.nan),
        cmap=cmap,
        extent=(c, c + a * cols, f + e * rows, f),
        origin="upper",
        interpolation=interpolation,
        zorder=1,
    )


def _shade_on(ax: Axes, values: np.ndarray, transform: tuple, *, grey: bool = False) -> None:
    """The hillshade of the DEM, black-and-white over colours or grey on its own.

    Parameters
    ----------
    ax : Axes
        Axes of the map. From `figures.site._card_figure` or `figures.theme.new_figure`.
    values : np.ndarray
        Elevations of the DEM, (rows, columns). From `Site.dem`.
    transform : tuple
        Affine transform in rasterio order (a, b, c, d, e, f). From `Site.transform`.
    grey : bool, optional
        True draws the grey hillshade alone, False black and white over colours.
    """
    a, _, c, _, e, f = transform
    rows, cols = values.shape
    altitude = np.where(np.isfinite(values), values, np.nan)
    shade = shade_of(altitude, abs(a), abs(e), theme.style_of(ax), grey=grey)
    if grey:
        ax.imshow(
            shade,
            cmap="gray",
            vmin=0.0,
            vmax=1.0,
            extent=(c, c + a * cols, f + e * rows, f),
            origin="upper",
            interpolation="bilinear",
            zorder=1,
        )
        return
    ax.imshow(
        shade,
        extent=(c, c + a * cols, f + e * rows, f),
        origin="upper",
        interpolation="bilinear",
        zorder=2,
    )


def _locator(ax: Axes, site: Site, below: float) -> None:
    """A small map of the whole DEM the site was cut from, with the site as a rectangle.

    Parameters
    ----------
    ax : Axes
        Axes of the site map, from `figures.theme.new_figure`.
    site : Site
        Site of the project, no locator is drawn without its `routed` DEM.
    below : float
        Share of the DEM under which the site gets a locator, from `[figures.site]`.
    """
    style = theme.style_of(ax)
    routed = site.routed
    left, bottom, right, top = site.bounds
    if routed is None or (right - left) * (top - bottom) > below * abs(
        routed.values.size * routed.transform[0] * routed.transform[4]
    ):  # a site as large as its DEM needs no locator
        return
    values = np.asarray(routed.values, dtype=float)
    step = max(1, max(values.shape) // 200)
    held = values[::step, ::step]
    inset = ax.inset_axes([0.02, 0.77, 0.21, 0.21])
    a, _, c, _, e, f = routed.transform
    rows, cols = held.shape
    inset.imshow(
        np.where(np.isfinite(held), held, np.nan),
        cmap="Greys",
        extent=(c, c + a * step * cols, f + e * step * rows, f),
        origin="upper",
        zorder=1,
    )
    inset.add_patch(
        Rectangle(
            (left, bottom),
            right - left,
            top - bottom,
            fill=False,
            edgecolor=style.colours.outlet,
            linewidth=1.2,
            zorder=3,
        )
    )
    inset.set_xticks([])
    inset.set_yticks([])
    for spine in inset.spines.values():
        spine.set_linewidth(style.line_width)


def _geology_on(ax: Axes, site: Site, data: Data, smallest_unit: float) -> None:
    """The geological units as polygons with their names in the legend, or as classes.

    A vector unit is drawn as one patch per polygon, exterior ring and holes together, so a
    unit that fills the hole of another is not painted over. A raster unit is one colour per
    class whatever their number, the no-data colour for the pixels that hold no class, and
    no interpolation (a bilinear blend of class codes invents classes at the edges).

    Parameters
    ----------
    ax : Axes
        Axes of the map, from `figures.theme.new_figure`.
    site : Site
        Site of the project.
    data : Data
        Loaded sources of a prepare run, by variable.
    smallest_unit : float
        Share of the catchment below which a unit of the vector map is grouped into Other, from
        `[figures.site]`.

    Raises
    ------
    DisplayError
        When no geology is loaded, or its raster holds no class.
    """
    style = theme.style_of(ax)
    geology = data.get("geology")
    if geology is None or (geology.features is None and not geology.rasters):
        raise DisplayError(
            "[data.geology] loaded nothing over this domain: add a source to draw the geology",
            code="E700",
        )
    if geology.features is not None:
        units = _geology_units(site, geology, smallest_unit)
        handles = []
        for (label, _share, geometry), colour in zip(
            units, theme.colours(len(units), style), strict=True
        ):
            for part in _polygon_parts(geometry):
                ax.add_patch(_polygon_patch(part, colour, style.colours.paper))
            handles.append(Patch(facecolor=colour, edgecolor=style.colours.paper, label=label))
        ax.set_facecolor(style.colours.paper)
    else:
        raster = geology.rasters[0]
        codes = classes_of(raster)
        keys = sorted(codes)
        if not keys:
            raise DisplayError(
                "the geology raster holds no class over this domain: check its codes and nodata",
                code="E700",
            )
        colours = theme.colours(len(keys), style)
        cmap = ListedColormap(colours)
        cmap.set_bad(style.colours.no_data)  # the pixels with no class
        values = np.asarray(raster.values, dtype=float)
        drawn = _raster_on(
            ax,
            np.where(np.isin(values, keys), values, np.nan),
            raster.transform,
            cmap,
            interpolation="nearest",
        )
        drawn.set_norm(BoundaryNorm([keys[0] - 0.5, *(k + 0.5 for k in keys)], len(keys)))
        descriptions = geology.values if isinstance(geology, GeologyLoaded) else {}
        handles = [
            Patch(facecolor=c, label=str(descriptions.get(codes[k], codes[k])))
            for c, k in zip(colours, keys, strict=True)
        ]
    ax.figure.legend(
        handles=handles,
        loc="outside center right",
        fontsize=style.small_text_size,
        frameon=False,
        title="Geology",
    )


def _polygon_parts(geometry: Any) -> list[Any]:
    """The polygons of a geometry, a single one included.

    Parameters
    ----------
    geometry : Any
        Geometry of shapely, possibly None or empty. Set in `figures.site._geology_on`.

    Returns
    -------
    list[Any]
        Its polygons.
    """
    import shapely

    if geometry is None or shapely.is_empty(geometry):
        return []
    if shapely.get_type_id(geometry) == 3:
        return [geometry]
    return [part for part in shapely.get_parts(geometry) if shapely.get_type_id(part) == 3]


def _polygon_patch(poly: Any, colour: str, edge: str) -> PathPatch:
    """One polygon as a patch of all its rings: the fill leaves the holes out.

    `orient` winds the exterior counter-clockwise and the holes clockwise, the two windings
    the nonzero fill rule of matplotlib needs to cut the holes.

    Parameters
    ----------
    poly : Any
        Polygon with its holes, from `figures.site._polygon_parts`.
    colour : str
        Fill colour. Set in `figures.site._geology_on`.
    edge : str
        Edge colour. From `Colours.paper`.

    Returns
    -------
    PathPatch
        Patch of all the rings, whose fill leaves the holes out.
    """
    import shapely

    poly = shapely.geometry.polygon.orient(poly, sign=1.0)
    vertices, codes = [], []
    for ring in (poly.exterior, *poly.interiors):
        xy = np.asarray(ring.coords)
        vertices.append(xy)
        ring_codes = np.full(len(xy), Path.LINETO)
        ring_codes[0], ring_codes[-1] = Path.MOVETO, Path.CLOSEPOLY
        codes.append(ring_codes)
    return PathPatch(
        Path(np.concatenate(vertices), np.concatenate(codes)),
        facecolor=colour,
        edgecolor=edge,
        linewidth=0.4,
        zorder=1,
    )


def _geology_units(
    site: Site, geology: Loaded, smallest_unit: float
) -> list[tuple[str, float, Any]]:
    """The units of the geological map with their share of the catchment, small ones grouped.

    The label is the description of `GeologyLoaded.values` when it has one, else the code.
    The geometry is the whole unit, holes included, the share reads its part inside the
    catchment.

    Parameters
    ----------
    site : Site
        Site of the project.
    geology : Loaded
        Loaded geology with vector features. Set in `figures.site._geology_on` or
        `figures.site._geology_row`.
    smallest_unit : float
        Share of the catchment below which a unit is grouped into Other, from `[figures.site]`.

    Returns
    -------
    list[tuple[str, float, Any]]
        Tuples (label, share of the catchment, geometry), the largest first and Other last.
    """
    import shapely

    frame = geology.features
    code_field = geology.code_field if isinstance(geology, GeologyLoaded) else "zone_key"
    if code_field not in frame.columns:
        code_field = "zone_key" if "zone_key" in frame.columns else frame.columns[0]
    outline = site.polygons.get("watershed") or site.outline
    whole = outline.area if outline is not None else site.dem.size * site.dx * site.dy
    descriptions = geology.values if isinstance(geology, GeologyLoaded) else {}
    shares = []
    for code, part in frame.groupby(frame[code_field].astype(str)):
        geometry = part.geometry.union_all()
        inside = shapely.intersection(geometry, outline) if outline is not None else geometry
        share = float(inside.area) / whole if whole > 0 else 0.0
        shares.append((str(descriptions.get(code, code)), share, geometry))
    shares.sort(key=lambda row: -row[1])
    kept = [row for row in shares if row[1] >= smallest_unit]
    rest = [row for row in shares if row[1] < smallest_unit]
    if rest:
        kept.append(
            (
                "Other",
                sum(r[1] for r in rest),
                shapely.union_all([r[2] for r in rest]),
            )
        )
    return kept


def _raster_units(site: Site, geology: Loaded, smallest_unit: float) -> list[tuple[str, float]]:
    """The classes of a raster geology with their share of the pixels inside the catchment.

    Parameters
    ----------
    site : Site
        Site of the project.
    geology : Loaded
        Loaded geology with a raster of classes. Set in `figures.site._geology_row`.
    smallest_unit : float
        Share of the catchment below which a unit is grouped into Other, from `[figures.site]`.

    Returns
    -------
    list[tuple[str, float]]
        Tuples (label, share of the pixels in the catchment), the largest first and Other last.
    """
    raster = geology.rasters[0]
    codes = classes_of(raster)
    values = np.asarray(raster.values, dtype=float)
    outline = site.polygons.get("watershed") or site.outline
    inside = _pixels_in(raster.transform, raster.shape, outline) if outline is not None else None
    total = int(inside.sum()) if inside is not None else int(np.isfinite(values).sum())
    descriptions = geology.values if isinstance(geology, GeologyLoaded) else {}
    shares = []
    for code, key in sorted(codes.items()):
        count = (values == code) & inside if inside is not None else values == code
        share = float(count.sum()) / total if total else 0.0
        shares.append((str(descriptions.get(key, key)), share))
    shares.sort(key=lambda row: -row[1])
    return _grouped(shares, smallest_unit)


def _grouped(units: list[tuple[str, float]], smallest_unit: float) -> list[tuple[str, float]]:
    """The units above the small share, the smaller ones grouped into Other.

    Parameters
    ----------
    units : list[tuple[str, float]]
        Tuples (label, share) of the units. Set in `figures.site._geology_row` or
        `figures.site._raster_units`.
    smallest_unit : float
        Share below which a unit is grouped into Other, from `[figures.site]`.

    Returns
    -------
    list[tuple[str, float]]
        Units at or above the share, then Other when some are below.
    """
    kept = [row for row in units if row[1] >= smallest_unit]
    rest = [row for row in units if row[1] < smallest_unit]
    if rest:
        kept.append(("Other", sum(row[1] for row in rest)))
    return kept


def _streams_of(site: Site, data: Data) -> Any:
    """The mapped streams of [data.hydrography], else the network drawn from the DEM.

    Parameters
    ----------
    site : Site
        Site of the project.
    data : Data
        Loaded sources of a prepare run, by variable.

    Returns
    -------
    Any
        Stream lines in the CRS of the site, None when there is none.
    """
    hydrography = data.get("hydrography")
    lines = hydrography.features if hydrography is not None else None
    if lines is None:
        lines = site.network
    if lines is None or len(lines) == 0:
        return None
    crs = getattr(lines, "crs", None)
    if crs is not None and str(crs) != str(site.crs):
        lines = lines.to_crs(site.crs)
    return lines


# -- the records ------------------------------------------------------------------------------


def records(
    site: Site,
    data: Data,
    variable: Variable,
    *,
    width: theme.Width = "double",
    style: theme.Look = theme.Style(),
    options: Shown = SiteFigures(),
) -> Figure:
    """The records of one variable: one line per record, one panel per record when they are many.

    A line breaks where the record has no sample for more than `options.gap_factor` times its usual
    step, and a record of scattered samples (usual step above `options.scatter_step`, or steps all
    over the place)
    is drawn with dots and no line. The unit is on the axis. The intermittence of the
    streams (`flow_state`, ONDE) draws the state of each visit as a coloured dot; the water
    quality draws one panel per parameter.

    Parameters
    ----------
    site : Site
        Site of the project.
    data : Data
        Loaded sources of a prepare run, by variable.
    variable : Variable
        Record variable to draw, such as discharge, groundwater_level or flow_state.
    width : theme.Width, optional
        Width on the page, 85, 120 or 180 mm.
    style : theme.Look, optional
        Look shared by every figure, from `[figures.style]`.
    options : Shown, optional
        What the figures of a site show, from `[figures.site]`.

    Returns
    -------
    Figure
        Figure of the records of the variable.

    Raises
    ------
    DisplayError
        When no record of the variable is loaded.
    """
    found = _records_of(data, variable)
    if not found:
        raise DisplayError(
            f"no {variable} record is loaded: add a [data.{variable}] source", code="E700"
        )
    if variable == "flow_state":
        return _states_figure(found, width, options, style)
    if variable == "water_quality":
        return _quality_figure(found, width, options, style)
    return _series_figure(found, variable, width, options, style)


def _record_names(found: tuple[Record, ...]) -> list[str]:
    """Name each record for the legend.

    The name is the station id, with its source too when two records share one id.

    Parameters
    ----------
    found : tuple[Record, ...]
        Records of one variable, from `figures.site._records_of`.

    Returns
    -------
    list[str]
        One name per record.
    """
    ids = [str(r.station_id) for r in found]
    return [
        station if ids.count(station) == 1 else f"{station} ({rec.source})"
        for station, rec in zip(ids, found, strict=True)
    ]


def _series_figure(
    found: tuple[Record, ...],
    variable: str,
    width: theme.Width,
    options: SiteFigures,
    style: theme.Style,
) -> Figure:
    """One record per line on one panel, or one panel per record above `max_lines` records.

    Parameters
    ----------
    found : tuple[Record, ...]
        Records of one variable, from `figures.site._records_of`.
    variable : str
        Name of the record variable.
    width : theme.Width
        Width on the page, "single", "medium" or "double".
    options : SiteFigures
        What the figures of a site show, from `[figures.site]`.
    style : theme.Style
        Look of the figure, from `[figures.style]`.

    Returns
    -------
    Figure
        Figure of the series.
    """
    names = _record_names(found)
    unit = next((r.unit for r in found if r.unit), "")
    rows = 1 if len(found) <= options.max_lines else len(found)
    fig, axes = theme.new_figure(
        width, 0.32 if rows > 1 else 0.5, rows, 1, sharex=True, style=style
    )
    panels = [ax for ax in axes.flat if ax.get_visible()]
    colours = theme.colours(len(found), style)
    if rows == 1:
        ax = panels[0]
        for rec, name, colour in zip(found, names, colours, strict=True):
            _record_on(ax, rec, colour, name, options)
        theme.dress(ax, ylabel=_axis_label(variable, unit))
        theme.legend(ax, ncols=2)
        theme.title(ax, variable.replace("_", " ").capitalize())
    else:
        for ax, rec, name, colour in zip(panels, found, names, colours, strict=True):
            _record_on(ax, rec, colour, name, options)
            theme.dress(ax, ylabel=written_unit(unit) if ax is panels[-1] else "")
            theme.title(ax, name)
        theme.title(panels[0], right=variable.replace("_", " ").capitalize())
        theme.letter(panels)
    return fig


def _record_on(ax: Axes, rec: Record, colour: str, label: str, options: SiteFigures) -> None:
    """One record on an axis: a line that breaks at its gaps, or dots when it is scattered.

    Parameters
    ----------
    ax : Axes
        Axes that receive the record, from `figures.theme.new_figure`.
    rec : Record
        Record to draw. Set in `figures.site._series_figure`.
    colour : str
        Colour of the record. Set in `figures.site._series_figure`.
    label : str
        Name in the legend. Set in `figures.site._series_figure`.
    options : SiteFigures
        What the figures of a site show, from `[figures.site]`.
    """
    style = theme.style_of(ax)
    stamps, values = _series_of_record(rec, options.gap_factor)
    if _is_scattered(rec, options):
        ax.plot(
            stamps, values, linestyle="none", marker="o", markersize=3, color=colour, label=label
        )
    else:
        ax.plot(stamps, values, color=colour, linewidth=style.data_line_width, label=label)


def _states_figure(
    found: tuple[Record, ...], width: theme.Width, options: SiteFigures, style: theme.Style
) -> Figure:
    """The ONDE flow state of each visit as a coloured dot, one panel per record.

    Parameters
    ----------
    found : tuple[Record, ...]
        Records of flow states, from `figures.site._records_of`.
    width : theme.Width
        Width on the page, "single", "medium" or "double".
    options : SiteFigures
        What the figures of a site show, from `[figures.site]`.
    style : theme.Style
        Look of the figure, from `[figures.style]`.

    Returns
    -------
    Figure
        One panel of coloured visits per record.
    """
    names = _record_names(found)
    fig, axes = theme.new_figure(width, 0.3, len(found), 1, sharex=True, style=style)
    panels = [ax for ax in axes.flat if ax.get_visible()]
    colours = {code: getattr(style.colours, key) for code, _label, key in ONDE_STATES}
    for ax, rec, name in zip(panels, found, names, strict=True):
        stamps, values = _series_of_record(rec, options.gap_factor)
        kept = np.isfinite(values)
        ax.scatter(
            np.asarray(stamps)[kept],
            values[kept],
            marker="|",
            s=60,
            linewidths=1.2,
            c=[colours.get(int(v), style.colours.reference) for v in values[kept]],
        )
        ax.set_yticks([code for code, _label, _c in ONDE_STATES])
        ax.set_yticklabels([label for _code, label, _c in ONDE_STATES])
        ax.set_ylim(0.5, 5.5)
        theme.dress(ax, ylabel="flow state" if ax is panels[-1] else "")
        theme.title(ax, name)
    theme.letter(panels)
    return fig


def _quality_figure(
    found: tuple[Record, ...], width: theme.Width, options: SiteFigures, style: theme.Style
) -> Figure:
    """The water quality, one panel per parameter, one record per line on each panel.

    Parameters
    ----------
    found : tuple[Record, ...]
        Water quality records, from `figures.site._records_of`.
    width : theme.Width
        Width on the page, "single", "medium" or "double".
    options : SiteFigures
        What the figures of a site show, from `[figures.site]`.
    style : theme.Style
        Look of the figure, from `[figures.style]`.

    Returns
    -------
    Figure
        One panel per parameter.
    """
    names = _record_names(found)
    by_param: dict[str, list[tuple[Record, str]]] = {}
    for rec, name in zip(found, names, strict=True):
        by_param.setdefault(str(rec.variable or "water_quality"), []).append((rec, name))
    fig, axes = theme.new_figure(width, 0.32, len(by_param), 1, sharex=True, style=style)
    panels = [ax for ax in axes.flat if ax.get_visible()]
    stations = sorted({str(r.station_id) for r in found})
    colours = dict(zip(stations, theme.colours(len(stations), style), strict=True))
    for ax, (param, recs) in zip(panels, by_param.items(), strict=True):
        unit = next((r.unit for r, _ in recs if r.unit), "")
        for rec, name in recs:
            stamps, values = _series_of_record(rec, options.gap_factor)
            if _is_scattered(rec, options):
                ax.plot(
                    stamps,
                    values,
                    linestyle="none",
                    marker="o",
                    markersize=2.5,
                    color=colours[str(rec.station_id)],
                    label=name,
                )
            else:
                ax.plot(
                    stamps,
                    values,
                    color=colours[str(rec.station_id)],
                    linewidth=style.data_line_width,
                    marker="o",
                    markersize=2.5,
                    label=name,
                )
        theme.dress(ax, ylabel=_axis_label(param, unit))
        theme.title(ax, param)
    if len(colours) > 1:
        theme.legend(panels[0], ncols=2)
    theme.letter(panels)
    return fig


def _series_of_record(
    rec: Record, gap_factor: float | None = None
) -> tuple[np.ndarray, np.ndarray]:
    """Read the stamps and values of a record.

    A value that is not finite is NaN. With `gap_factor`, one NaN point is inserted at each gap
    wider than this times the usual step, so a line breaks there.

    Parameters
    ----------
    rec : Record
        Record to read.
    gap_factor : float | None, optional
        Gap, in usual steps, above which the line breaks, None to insert nothing. From
        `SiteFigures.gap_factor`.

    Returns
    -------
    stamps : np.ndarray
        Dates of the samples.
    values : np.ndarray
        Values as floats, in the unit of the record.
    """
    stamps = pd.to_datetime(np.asarray(rec.stamps)).to_numpy()
    raw = np.asarray(rec.values, dtype=float)
    values = np.where(np.isfinite(raw), raw, np.nan)
    if gap_factor is not None and stamps.size > 1:
        big = np.flatnonzero(np.diff(stamps) > gap_factor * np.median(np.diff(stamps)))
        if big.size:
            # a NaN at the stamp before the gap: both segments around it are left undrawn
            stamps = np.insert(stamps, big + 1, stamps[big])
            values = np.insert(values, big + 1, np.nan)
    return stamps, values


def _is_scattered(rec: Record, options: SiteFigures) -> bool:
    """Say whether a record is made of scattered samples.

    It is when its usual step is above `scatter_step` days, or its gaps are all over.

    Parameters
    ----------
    rec : Record
        Record to read. Set in `figures.site._quality_figure` or `figures.site._series_figure`.
    options : SiteFigures
        What the figures of a site show, from `[figures.site]`.

    Returns
    -------
    bool
        True when the record is drawn with dots.
    """
    stamps = pd.to_datetime(np.asarray(rec.stamps)).to_numpy()
    if stamps.size < 2:
        return True
    steps = np.diff(stamps) / np.timedelta64(1, "D")
    usual = float(np.median(steps))
    if usual > options.scatter_step:
        return True
    return bool((steps > options.gap_factor * usual).mean() > options.scatter_gap_share)


def _axis_label(variable: str, unit: str) -> str:
    """Write the label of an axis, the variable with its unit.

    Parameters
    ----------
    variable : str
        Name of the variable.
    unit : str
        Unit of the records, empty for none. Set in `figures.site._quality_figure` or
        `figures.site._series_figure`.

    Returns
    -------
    str
        Label of the axis.
    """
    name = variable.replace("_", " ").capitalize()
    return f"{name} ({written_unit(unit)})" if unit else name


# -- the climate ------------------------------------------------------------------------------


def climate_summary(
    site: Site, data: Data, *, width: theme.Width = "double", style: theme.Look = theme.Style()
) -> Figure:
    """The mean precipitation and potential evapotranspiration of each month, in mm/day.

    The totals sit on the right of the title: a yearly total when the twelve months are there,
    else the total over the months the records cover, with their names.
    Both come from the records or the grids of [data.precipitation] and [data.pet], averaged
    over their stations or cells.

    Parameters
    ----------
    site : Site
        Site of the project.
    data : Data
        Loaded sources of a prepare run, by variable.
    width : theme.Width, optional
        Width on the page, 85, 120 or 180 mm.
    style : theme.Look, optional
        Look shared by every figure, from `[figures.style]`.

    Returns
    -------
    Figure
        Bars of the monthly precipitation and potential evapotranspiration.

    Raises
    ------
    DisplayError
        When neither precipitation nor PET is loaded.
    """
    rain = monthly_of(data.get("precipitation"))
    pet = monthly_of(data.get("pet"))
    if rain is None and pet is None:
        raise DisplayError(
            "neither [data.precipitation] nor [data.pet] is loaded: add one to draw the climate",
            code="E700",
        )
    unit = _unit_of(data.get("precipitation")) or _unit_of(data.get("pet")) or "mm/day"
    fig, axes = theme.new_figure(width, 0.45, style=style)
    ax = axes[0, 0]
    months = np.arange(1, 13)
    side = 0.0 if rain is None or pet is None else 0.2
    if rain is not None:
        ax.bar(months - side, rain, 0.4, color=style.colours.recharge, label="Precipitation")
    if pet is not None:
        ax.bar(months + side, pet, 0.4, color=style.colours.evapotranspiration, label="PET")
    totals = ([] if rain is None else [_total_text(rain, "P")]) + (
        [] if pet is None else [_total_text(pet, "PET")]
    )
    theme.title(ax, "Monthly climatology", right="   ".join(totals))
    theme.dress(ax, ylabel=f"Mean daily rate ({unit})", grid=False)
    ax.set_xticks(months)
    ax.set_xticklabels(list(MONTH_LETTERS))
    ax.grid(True, axis="y", color=style.colours.ink, alpha=0.1, linewidth=0.5)
    ax.set_axisbelow(True)
    theme.legend(ax)
    return fig


def _total_text(monthly: np.ndarray, label: str) -> str:
    """The total of a year from the mean daily rate of each month, in mm.

    A yearly total needs the twelve months; with fewer the text says which months it covers.

    Parameters
    ----------
    monthly : np.ndarray
        Mean daily rate of each month, NaN for a month without data, from `figures.site.monthly_of`.
    label : str
        Name of the quantity, such as P or PET.

    Returns
    -------
    str
        Total in mm with the months it covers when they are not all there.
    """
    monthly = np.asarray(monthly, dtype=float)
    present = np.isfinite(monthly)
    total = yearly_total(monthly)
    if bool(present.all()):
        return f"{label} {total:.0f} mm/yr"
    # the runs of months that follow each other, from one year to the next too
    firsts = [m for m in range(12) if present[m] and not present[m - 1]]
    spans = []
    for first in firsts:
        length = next(n for n in range(1, 13) if not present[(first + n) % 12])
        last = MONTH_NAMES[(first + length - 1) % 12]
        spans.append(MONTH_NAMES[first] + (f"-{last}" if length > 1 else ""))
    return f"{label} {total:.0f} mm over {', '.join(spans)}"


def monthly_of(loaded: Loaded | None) -> np.ndarray | None:
    """The mean of each month over the series of `loaded`, each with the same weight, in its unit.

    Parameters
    ----------
    loaded : Loaded | None
        Loaded variable, None when not loaded. Set in `figures.site.climate_summary`.

    Returns
    -------
    np.ndarray | None
        Mean of each of the twelve months, in the unit of the variable, None without a value.
    """
    if loaded is None:
        return None
    series = _series_of(loaded)
    if not series:
        return None
    each = [one.groupby(one.index.month).mean().reindex(range(1, 13)) for one in series]
    mean = pd.concat(each, axis=1).mean(axis=1).to_numpy(dtype=float)
    return None if np.all(np.isnan(mean)) else mean


def yearly_total(monthly: np.ndarray) -> float:
    """The sum over the known months of a mean daily rate, in mm for a rate in mm/day.

    Parameters
    ----------
    monthly : np.ndarray
        Mean daily rate of each of the twelve months, in mm/day. Set in `figures.site._total_text`.

    Returns
    -------
    float
        Sum over the known months, in mm.
    """
    return float(np.nansum(np.asarray(monthly) * np.asarray(DAYS_OF_MONTH)))


def _series_of(loaded: Loaded) -> list[pd.Series]:
    """Every series of a loaded variable: one per record, one per grid averaged over space.

    Parameters
    ----------
    loaded : Loaded
        Loaded variable with its records and gridded fields. Set in `figures.site.climate_summary`.

    Returns
    -------
    list[pd.Series]
        One series per record and per grid averaged over space.
    """
    out = [
        pd.Series(v, index=s) for s, v in (_series_of_record(r) for r in loaded.records) if len(s)
    ]
    for grid in loaded.fields:
        array = grid[next(iter(grid.data_vars))]
        time_dim = next((d for d in ("time", "t", "date") if d in array.dims), None)
        if time_dim is None:
            continue
        spatial = [d for d in array.dims if d != time_dim]
        out.append((array.mean(dim=spatial) if spatial else array).to_series())
    return out


def _unit_of(loaded: Loaded | None) -> str:
    """The unit a loaded variable is held in.

    Parameters
    ----------
    loaded : Loaded | None
        Loaded variable, None when not loaded. Set in `figures.site.climate_summary`.

    Returns
    -------
    str
        Unit of the variable, empty when none is known.
    """
    if loaded is None:
        return ""
    if loaded.records:
        return loaded.records[0].unit
    for grid in loaded.fields:
        return str(grid[next(iter(grid.data_vars))].attrs.get("units", ""))
    return ""


# -- the inventory ----------------------------------------------------------------------------


def stations(site: Site, data: Data) -> pd.DataFrame:
    """List the station records of every variable.

    One row per record with its kind, id, name, x, y, first and last day, number of values, share
    missing and source. `name` is the parameter of a water-quality record, else the station id. The
    coordinates are in the CRS of the site. The share missing is counted on days for a record
    sampled once a day or more: the days of the span without a finite value over the days of the
    span. A sparser record is irregular and its share is NaN.

    Parameters
    ----------
    site : Site
        Site whose CRS the coordinates take.
    data : Data
        Loaded sources of a prepare run, by variable.

    Returns
    -------
    pd.DataFrame
        Table of the station records.
    """
    rows = []
    for kind in sorted(data):
        for rec in data[kind].records:
            if not rec.stamps.size:
                continue
            stamps = np.asarray(rec.stamps)
            where = _xy_in(site, rec)
            rows.append(
                {
                    "kind": kind,
                    "id": str(rec.station_id),
                    "name": str(rec.variable)
                    if rec.variable not in (None, kind)
                    else str(rec.station_id),
                    "x": where[0] if where else np.nan,
                    "y": where[1] if where else np.nan,
                    "first": str(stamps.min().astype("datetime64[D]")),
                    "last": str(stamps.max().astype("datetime64[D]")),
                    "values": int(stamps.size),
                    "missing": _missing_share(rec),
                    "source": rec.source,
                }
            )
    return pd.DataFrame(
        rows,
        columns=["kind", "id", "name", "x", "y", "first", "last", "values", "missing", "source"],
    )


def _missing_share(rec: Record) -> float:
    """The days of the span of a record without a finite value, over the days of the span.

    Counted only for a record whose usual step is a day or less; a sparser record is
    irregular and gets NaN. A single sample has no step, so NaN too.

    Parameters
    ----------
    rec : Record
        Record to read. Set in `figures.site.stations`.

    Returns
    -------
    float
        Share between 0 and 1 of the days of the span without a finite value, NaN for a sparse or
        single sample record.
    """
    stamps = np.asarray(rec.stamps)
    if stamps.size < 2:
        return np.nan
    span_days = (
        stamps.max().astype("datetime64[D]") - stamps.min().astype("datetime64[D]")
    ) / np.timedelta64(1, "D") + 1.0  # the days the span covers, from its first to its last
    step_days = np.median(np.diff(stamps)) / np.timedelta64(1, "D")
    if step_days > 1.0 or span_days <= 0:
        return np.nan
    values = np.asarray(rec.values, dtype=float)
    held_days = np.unique(stamps[np.isfinite(values)].astype("datetime64[D]")).size
    return round(min(max(1.0 - held_days / span_days, 0.0), 1.0), 4)


def _card_rows(site: Site, data: Data, options: SiteFigures) -> list[tuple[str, str]]:
    """The numbers of the card: name, area, altitude, slope, streams, geology, stations, period.

    Parameters
    ----------
    site : Site
        Site of the project.
    data : Data
        Loaded sources of a prepare run, by variable.
    options : SiteFigures
        What the figures of a site show, from `[figures.site]`.

    Returns
    -------
    list[tuple[str, str]]
        Rows (label, value) of the card.
    """
    outline = site.polygons.get("watershed") or site.outline
    if outline is None:  # a site always has an outline, but the card still reads without one
        import shapely

        outline = shapely.box(*site.bounds)
    dem = np.asarray(site.dem, dtype=float)
    inside = np.isfinite(dem) & _pixels_in(site.transform, site.shape, outline)
    held = dem[inside]
    area_km2 = float(site.metadata.get("catch_area") or 0.0) or outline.area / 1e6
    gy, gx = np.gradient(np.where(np.isfinite(dem), dem, np.nan), site.dy, site.dx)
    streams = _streams_of(site, data)
    # the union counts each stream line once, whatever the number of geometries that hold it
    length_km = (
        None
        if streams is None
        else float(streams.clip(outline).geometry.union_all().length) / 1000.0
    )
    rows = [
        ("Name", site.name),
        ("Area", f"{area_km2:.2f} km²"),
        ("Altitude", f"{held.min():.0f} to {held.max():.0f} m"),
        ("Mean slope", f"{float(np.nanmean(np.hypot(gx, gy)[inside])) * 100:.1f} %"),
        ("Stream length", "not loaded" if length_km is None else f"{length_km:.1f} km"),
        ("Drainage density", "-" if length_km is None else f"{length_km / area_km2:.2f} km/km²"),
        ("Geology", _geology_row(site, data, options)),
    ]
    counts = {k: len(_records_of(data, k)) for k in STATION_KINDS}
    rows.append(("Stations", ", ".join(f"{k} {n}" for k, n in counts.items() if n) or "none"))
    stamps = [np.asarray(r.stamps) for v in data.values() for r in v.records if r.stamps.size]
    if stamps:
        every = np.concatenate(stamps)
        rows.append(
            (
                "Period",
                f"{every.min().astype('datetime64[D]')} to {every.max().astype('datetime64[D]')}",
            )
        )
    else:
        rows.append(("Period", "no record"))
    return rows


def _geology_row(site: Site, data: Data, options: SiteFigures) -> str:
    """Write the geology of the card.

    One wrapped line per unit with its share, and how many units are left out. Reads the vector map
    and the raster classes alike.

    Parameters
    ----------
    site : Site
        Site of the project.
    data : Data
        Loaded sources of a prepare run, by variable.
    options : SiteFigures
        What the figures of a site show, from `[figures.site]`.

    Returns
    -------
    str
        Text of the card, "not loaded" without geology.
    """
    geology = data.get("geology")
    if geology is None or (geology.features is None and not geology.rasters):
        return "not loaded"
    if geology.features is not None:
        grouped = _geology_units(site, geology, options.smallest_unit)
        units = [(label, share) for label, share, _geometry in grouped]
    else:
        units = _raster_units(site, geology, options.smallest_unit)
    units = _grouped(units, options.smallest_unit)
    lines = []
    for label, share in units[: options.max_units]:
        lines += textwrap.wrap(f"{label} {share * 100:.0f} %", CARD_WRAP) or [""]
    if len(units) > options.max_units:
        lines.append(f"and {len(units) - options.max_units} more units")
    return "\n".join(lines)


def _pixels_in(transform: tuple, shape: tuple[int, int], outline: Any) -> np.ndarray:
    """The pixels of a raster whose centre is inside a polygon.

    Parameters
    ----------
    transform : tuple
        Affine transform in rasterio order (a, b, c, d, e, f). From `Loaded.rasters` or
        `Site.transform`.
    shape : tuple[int, int]
        Number of rows and of columns of the raster. From `Loaded.rasters` or `Site.shape`.
    outline : Any
        Polygon in the CRS of the raster. Set in `figures.site._card_rows` or
        `figures.site._raster_units`.

    Returns
    -------
    np.ndarray
        Mask (rows, columns) of the pixels whose centre is inside.
    """
    import shapely

    a, _, c, _, e, f = transform
    rows, cols = shape
    x, y = np.meshgrid(c + a * (np.arange(cols) + 0.5), f + e * (np.arange(rows) + 0.5))
    shapely.prepare(outline)
    return shapely.contains_xy(outline, x, y)


# -- the card of a run --------------------------------------------------------------------------


def id_card(
    run: Run, *, width: theme.Width = "double", style: theme.Look = theme.Style()
) -> Figure:
    """The card of a run: the ground with the streams and the outlet beside its numbers.

    The streams are the mapped ones when the run holds them, else the network routed on the
    DEM, and the lakes are drawn too. The table gets the height its rows need whatever the
    shape of the domain.

    Parameters
    ----------
    run : Run
        Run whose card is drawn.
    width : theme.Width, optional
        Width on the page, 85, 120 or 180 mm.
    style : theme.Look, optional
        Look shared by every figure, from `[figures.style]`.

    Returns
    -------
    Figure
        Ground map with the numbers of the run.
    """
    back = _card_backdrop(run)
    ground = run.field("ground_altitude").values.astype(float)
    how = shown("ground_altitude")
    norm, extend = norm_of(np.where(back.active, ground, np.nan), how, None, False)
    rows = _fact_rows(run)
    (x0, y0), (x1, y1) = (
        back.grid.vertices[:, :2].min(axis=0),
        back.grid.vertices[:, :2].max(axis=0),
    )
    aspect = (y1 - y0) / (x1 - x0)
    fig, map_ax, card_ax, fitted = _card_figure(width, _n_lines(rows), aspect, style)
    drawn = draw_cells(map_ax, back, ground, how, norm)
    overlay(map_ax, back, ("outline", "streams", "outlet", "lakes"))
    theme.colour_bar(map_ax, drawn, how.title, extend=extend)
    theme.title(map_ax, "Ground")
    _card_on(card_ax, rows, run.name)
    if fitted:
        theme.fit_the_map(fig)
    return theme.signed(fig, run)


def _card_backdrop(run: Run) -> Any:
    """The backdrop of the id card: the observed streams, else the routed network, and the lakes.

    Parameters
    ----------
    run : Run
        Run whose streams and lakes are read.

    Returns
    -------
    Any
        Backdrop of the map.
    """
    back = backdrop_of(run)
    if back.streams is None and "stream_network" in run.tables():
        back = backdrop_of(run, streams=run.table("stream_network"))
    return back


def _fact_rows(run: Run) -> list[tuple[str, str]]:
    """Solver, period, steps, cells, layers, K, Sy, thickness, mean recharge, budget error, scores.

    Parameters
    ----------
    run : Run
        Run whose numbers are read.

    Returns
    -------
    list[tuple[str, str]]
        Rows (label, value) of the card.
    """
    data = run.dataset()
    facts = run.manifest()["facts"]
    starts, ends, dated = time_bounds_of(run)
    first, last = starts[0].astype("datetime64[s]"), (ends[-1] - 1).astype("datetime64[s]")
    days = (ends[-1] - starts[0]) / DAY_S
    if bool(np.all(data["period_steady"].values)):
        span = "steady state"
    elif dated:
        span = f"{first.astype('datetime64[D]')} to {last.astype('datetime64[D]')}"
    else:
        span = f"{days:g} days"
    rows = [
        ("Solver", str(facts.get("solver", "?"))),
        ("Period", span),
        ("Steps", str(len(starts))),
        ("Cells", str(run.grid().n_cells)),
        ("Layers", str(int(data["layer_bottom"].shape[0]))),
        ("K", _param_text(run, "K")),
        ("Sy", _param_text(run, "Sy")),
        ("Thickness", _param_text(run, "thickness")),
        ("Mean recharge", _recharge_text(run)),
        ("Budget error", _budget_error_text(run)),
    ]
    for name in SCORES:
        try:
            rows.append((name.upper(), f"{run.score('discharge', name):.3f}"))
        except HmpError:
            rows.append((name.upper(), "no record"))
    return rows


PARAM_FIELDS = {
    "K": "hydraulic_conductivity",
    "Sy": "specific_yield",
    "Ss": "specific_storage",
}
"""The run field that holds a parameter the project gave as a map."""


def _param_text(run: Run, name: str) -> str:
    """One value with its unit, the range of its zones, the range of its map, or '-'.

    A parameter given as a map has no value in the table parameters, its numbers are the
    field of the run, and the card says it is a map with its range. A unit of "1" is not
    printed.

    Parameters
    ----------
    run : Run
        Run whose table `parameters` and fields are read.
    name : str
        Name of the parameter, such as K, Sy or thickness.

    Returns
    -------
    str
        One value with its unit, the range of its zones or of its map, or "-".
    """
    params = run.table("parameters") if "parameters" in run.tables() else None
    if params is None or not len(params):
        return "-"
    rows = params[params["param_name"] == name]
    if not len(rows):
        return "-"
    unit = str(rows["unit"].iloc[0])
    unit = "" if unit in ("1", "none", "") else f" {unit}"
    values = rows["value"].to_numpy(dtype=float)
    if np.all(np.isfinite(values)):
        if len(values) == 1:
            return f"{values[0]:g}{unit}"
        return f"{len(values)} zones, {values.min():g} to {values.max():g}{unit}"
    field = PARAM_FIELDS.get(name)
    if field is None and name == "thickness":
        values = run.field("layer_top").values[0] - run.field("layer_bottom").values[-1]
    elif field is not None:
        try:
            values = np.asarray(run.field(field).values, dtype=float)
        except HmpError:
            return "-"
    else:
        return "-"
    held = values[np.isfinite(values)]
    if not held.size:
        return "-"
    return f"map, {held.min():g} to {held.max():g}{unit}"


def _recharge_text(run: Run) -> str:
    """The mean recharge over the catchment and the run, mm/day.

    Parameters
    ----------
    run : Run
        Run whose recharge is read.

    Returns
    -------
    str
        Mean recharge over the catchment and the run, in mm/day, or "-".
    """
    try:
        rate = catchment_recharge(run)
    except HmpError:
        return "-"
    starts, ends, _ = time_bounds_of(run)
    return f"{np.average(rate, weights=ends - starts) * MM_PER_DAY:.4g} mm/day"


def _budget_error_text(run: Run) -> str:
    """The largest closure error of the water over the periods, as the solver gives it.

    Parameters
    ----------
    run : Run
        Run whose table `mass_balance` is read.

    Returns
    -------
    str
        Largest closure error of the water in %, or "-".
    """
    if "mass_balance" not in run.tables():
        return "-"
    balance = run.table("mass_balance")
    water = balance.loc[balance["quantity"] == "water", "percent_error"].abs()
    return f"{water.max():.2g} %" if len(water) else "-"


# -- the small drawings -------------------------------------------------------------------------


def _n_lines(rows: list[tuple[str, str]]) -> int:
    """The lines the card table draws, one per row at least.

    Parameters
    ----------
    rows : list[tuple[str, str]]
        Rows (label, value) of a card. From `figures.site._card_rows` or `figures.site._fact_rows`.

    Returns
    -------
    int
        Number of lines the card draws.
    """
    return sum(str(value).count("\n") + 1 for _label, value in rows)


def _card_figure(
    width: theme.Width, n_lines: int, map_aspect: float, style: theme.Style
) -> tuple[Figure, Axes, Axes, bool]:
    """A figure with a map and its card table: the table axes is tall enough for its lines.

    Beside the map when the domain is as tall as wide (the figure grows until the table fits),
    under the map when the domain is wide. The last value says whether `theme.fit_the_map` may
    still resize the figure, which it may not when the table sits under the map.

    Parameters
    ----------
    width : theme.Width
        Width on the page, "single", "medium" or "double".
    n_lines : int
        Number of lines of the card, from `figures.site._n_lines`.
    map_aspect : float
        Height of the domain over its width. Set in `figures.site.id_card` or
        `figures.site.site_card`.
    style : theme.Style
        Look of the figure, from `[figures.style]`.

    Returns
    -------
    fig : Figure
        Figure.
    map_ax : Axes
        Axes of the map.
    card_ax : Axes
        Axes of the table.
    fitted : bool
        True when `theme.fit_the_map` may still resize the figure.
    """
    across = getattr(style, f"{width}_width") * theme.MM
    table_h = style.card_row_height * n_lines + style.card_title_height
    if map_aspect >= style.card_beside_aspect:
        fig, axes = theme.new_figure(
            width,
            max(1.0, table_h / across),
            1,
            2,
            style=style,
            gridspec_kw={"width_ratios": [1.7, 1.0]},
        )
        return fig, axes[0, 0], axes[0, 1], True
    map_h = across * map_aspect
    fig, axes = theme.new_figure(
        width,
        (map_h + table_h) / (2.0 * across),
        2,
        1,
        style=style,
        gridspec_kw={"height_ratios": [map_h, table_h]},
    )
    return fig, axes[0, 0], axes[1, 0], False


def _card_on(ax: Axes, rows: list[tuple[str, str]], title: str) -> None:
    """Draw the card table of (label, value) rows.

    The table has two columns, beside or under a map, with one share of the height per line a value
    wraps to.

    Parameters
    ----------
    ax : Axes
        Axes of the table, from `figures.site._card_figure`.
    rows : list[tuple[str, str]]
        Rows (label, value) of the card. From `figures.site._card_rows` or
        `figures.site._fact_rows`.
    title : str
        Title of the table. From `Run.name` or `Site.name`.
    """
    style = theme.style_of(ax)
    ax.set_axis_off()
    ax.set_title(title, loc="left", fontsize=style.title_size, pad=4)
    total = _n_lines(rows) or 1
    y = 0.98
    for label, value in rows:
        share = 0.96 * (str(value).count("\n") + 1) / total
        ax.text(
            0.0,
            y,
            label,
            transform=ax.transAxes,
            va="top",
            fontsize=style.text_size,
            fontweight="bold",
        )
        ax.text(0.52, y, str(value), transform=ax.transAxes, va="top", fontsize=style.text_size)
        y -= share


def _records_of(data: Data, variable: str) -> tuple[Record, ...]:
    """Give the records of a variable.

    Parameters
    ----------
    data : Data
        Loaded sources of a prepare run, by variable.
    variable : str
        Name of the variable.

    Returns
    -------
    tuple[Record, ...]
        Its records, empty when it is not loaded.
    """
    loaded = data.get(variable)
    return loaded.records if loaded is not None else ()


def _xy_in(site: Site, rec: Record) -> tuple[float, float] | None:
    """The (x, y) of a record in the CRS of the site, None when it has none.

    Parameters
    ----------
    site : Site
        Site whose CRS the point takes.
    rec : Record
        Record with its x, y and CRS. Set in `figures.site._common_on` or `figures.site.stations`.

    Returns
    -------
    tuple[float, float] | None
        Point (x, y) in the CRS of the site, None when the record has none.

    Raises
    ------
    DisplayError
        When the CRS of the record cannot be read.
    """
    if rec.x is None or rec.y is None:
        return None
    if rec.crs is not None and str(rec.crs) != str(site.crs):
        from pyproj import Transformer
        from pyproj.exceptions import CRSError

        try:
            x, y = Transformer.from_crs(rec.crs, site.crs, always_xy=True).transform(rec.x, rec.y)
        except CRSError as error:
            raise DisplayError(
                f"the crs {rec.crs!r} of station {rec.station_id!r} cannot be read: {error}",
                code="E701",
            ) from None
        return float(x), float(y)
    return float(rec.x), float(rec.y)


def figures_of_a_site(
    site: Site, data: Data, style: theme.Look, options: Shown
) -> dict[str, tuple[str, Callable[[], Figure]]]:
    """The figures of a prepared run, each with what it shows and the call that draws it.

    Parameters
    ----------
    site : Site
        Site to draw. From `Prepared.site`.
    data : Data
        Loaded sources of a prepare run, by variable.
    style : theme.Look
        Look shared by every figure, from `[figures.style]`.
    options : Shown
        What the figures of a site show, from `[figures.site]`.

    Returns
    -------
    dict[str, tuple[str, Callable[[], Figure]]]
        Name of each figure with its caption and its call.
    """
    on = {"style": style, "options": options}
    maps = {
        "map_relief": ("The ground and the outline of the catchment.", "relief"),
        "map_geology": ("The geological units under the catchment.", "geology"),
        "map_streams": ("The streams on the shaded ground.", "streams"),
    }
    asked = {
        name: (says, partial(site_map, site, data, show=show, **on))
        for name, (says, show) in maps.items()
    }
    asked["site_card"] = ("The catchment in numbers.", partial(site_card, site, data, **on))
    asked["climate"] = (
        "The mean rain and evapotranspiration of each month.",
        partial(climate_summary, site, data, style=style),
    )
    for kind, (_, label) in STATION_KINDS.items():
        says = f"The records of the stations: {label.lower()}."
        asked[f"records_{kind}"] = (says, partial(records, site, data, kind, **on))
    return asked


SHOWS = ("relief", "geology", "streams")
"""What `site_map` may show."""

STATION_KINDS = {
    "discharge": ("o", "Discharge"),
    "groundwater_level": ("^", "Groundwater level"),
    "flow_state": ("s", "Intermittence (ONDE)"),
    "water_quality": ("D", "Water quality"),
}
"""The station kinds drawn on a map, with their marker and legend label."""

ONDE_STATES = (
    (1, "Dry", "onde_dry"),
    (2, "Invisible", "onde_invisible"),
    (3, "Low", "onde_low"),
    (4, "Acceptable", "onde_acceptable"),
    (5, "Visible", "onde_visible"),
)
"""The ONDE flow states, 1 dry to 5 visible flow, with the name of their colour in `Colours`."""

MONTH_LETTERS = "JFMAMJJASOND"
"""The twelve month letters of the climate figure."""

MONTH_NAMES = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
"""The month names of the climate title when the records cover only some of them."""

DAYS_OF_MONTH = (31.0, 28.25, 31.0, 30.0, 31.0, 30.0, 31.0, 31.0, 30.0, 31.0, 30.0, 31.0)
"""The days of each month of a mean year, for the yearly totals of the climate figure."""

CARD_WRAP = 20
"""The characters per line of a card value, at 8 points in the narrow column of a card."""

FIGURES = {"id_card": id_card}
"""The figures of this family that take a run; the others are functions a script calls."""
