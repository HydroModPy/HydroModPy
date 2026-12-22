"""What is known of a site before any simulation: its maps, its records, its stations.

    from hydromodpy.figures import site as site_figures
    fig = site_figures.site_map(site, data, show="geology")   # a matplotlib Figure
    table = site_figures.stations(site, data)                # a DataFrame

`site` is the `Site` of a project (`terrain.dem.Site`) and `data` the dict of loaded
sources a prepare run holds (`prepared.step.loaded`, one `data.source.Loaded` per
variable). Nothing here solves. A figure whose data is absent raises `DisplayError`, so
the caller (a script or the overview page) can say what it lacks.
"""

from __future__ import annotations

import textwrap
from typing import Annotated, Any, Literal

import numpy as np
import pandas as pd
from matplotlib.axes import Axes
from matplotlib.colors import BoundaryNorm, LightSource, ListedColormap
from matplotlib.figure import Figure
from matplotlib.patches import Patch, PathPatch, Rectangle
from matplotlib.path import Path

from hydromodpy.data.geology import GeologyLoaded, classes_of
from hydromodpy.data.source import Loaded, Record
from hydromodpy.errors import DisplayError, HmpError, nearest
from hydromodpy.runs.run import Run
from hydromodpy.terrain.dem import Site

from . import theme
from .backdrop import SUN_AZIMUTH, backdrop_of, lines_on, overlay
from .maps import draw_cells
from .quantities import MM_PER_DAY, colour_map, norm_of, shown, written_unit
from .timeseries import DAY_S, SCORES, catchment_recharge, time_bounds_of

Show = Annotated[Literal["relief", "geology", "streams"], "what the map shows"]
Data = Annotated[dict[str, Loaded], "the loaded sources, `prepared.step.loaded`"]
Variable = Annotated[
    str, "the record variable to draw: discharge, groundwater_level, flow_state, water_quality, ..."
]


# -- the maps ---------------------------------------------------------------------------------


def site_map(
    site: Site, data: Data, *, show: Show = "relief", width: theme.Width = "double"
) -> Figure:
    """One map of the site: the DEM with its shade, the geology, or the hydrography.

    Every map carries the catchment outline, the mapped streams, the stations by kind,
    the outlet and a scale bar, and a small locator of the region when the site was cut
    from a larger DEM (`site.routed`).
    """
    if show not in SHOWS:
        raise DisplayError(f"no map {show!r}{nearest(show, SHOWS)}", code="E701")
    fig, axes = theme.new_figure(width, 1.0)
    _map_on(axes[0, 0], site, data, show)
    _locator(axes[0, 0], site)
    theme.fit_the_map(fig)
    return fig


def site_card(site: Site, data: Data, *, width: theme.Width = "double") -> Figure:
    """The card of the catchment: the relief map beside its table of numbers.

    The table gets the height its rows need whatever the shape of the domain: beside the map
    when the catchment is as tall as wide, under it when the map is wide.
    """
    rows = _card_rows(site, data)
    left, bottom, right, top = site.bounds
    fig, map_ax, card_ax, fitted = _card_figure(
        width, _n_lines(rows), (top - bottom) / (right - left)
    )
    _map_on(map_ax, site, data, "relief")
    _card_on(card_ax, rows, site.name)
    if fitted:
        theme.fit_the_map(fig)
    return fig


def _map_on(ax: Axes, site: Site, data: Data, show: str) -> None:
    """The base layer of `show`, then what every map carries."""
    if show == "relief":
        drawn = _raster_on(ax, site.dem, site.transform, colour_map("relief"))
        _shade_on(ax, site.dem, site.transform)
        theme.colour_bar(ax, drawn, shown("ground_altitude").title)
        theme.title(ax, "Relief")
    elif show == "geology":
        _geology_on(ax, site, data)
        theme.title(ax, "Geology")
    else:
        if _streams_of(site, data) is None:
            raise DisplayError(
                "no stream to draw: add a [data.hydrography] source, or let [site] draw the network "
                "of the DEM",
                code="E700",
            )
        _shade_on(ax, site.dem, site.transform, grey=True)
        theme.title(ax, "Hydrography")
    _common_on(ax, site, data)


def _common_on(ax: Axes, site: Site, data: Data) -> None:
    """The outline, the mapped streams, the stations by kind, the outlet, the scale bar."""
    left, bottom, right, top = site.bounds
    ax.set_xlim(left, right)
    ax.set_ylim(bottom, top)
    outline = site.polygons.get("watershed") or site.outline
    if outline is not None:
        lines_on(ax, outline.boundary, theme.COLOURS["outline"], 2.5 * theme.LINE)
    streams = _streams_of(site, data)
    if streams is not None:
        lines_on(
            ax, streams.geometry.union_all(), theme.COLOURS["streams"], 1.6 * theme.LINE, halo=True
        )
    kinds = [k for k in STATION_KINDS if any(_xy_in(site, r) for r in _records_of(data, k))]
    for (kind, marker, label), colour in zip(
        [(k, *STATION_KINDS[k]) for k in kinds], theme.colours(len(kinds)), strict=True
    ):
        points = [p for r in _records_of(data, kind) if (p := _xy_in(site, r)) is not None]
        if points:
            ax.plot(
                *np.asarray(points).T,
                marker,
                color=colour,
                markersize=5,
                markeredgecolor="black",
                markeredgewidth=theme.LINE,
                linestyle="none",
                label=label,
                zorder=12,
            )
    if site.outlet is not None:
        ax.plot(
            *site.outlet,
            "v",
            color=theme.COLOURS["outlet"],
            markersize=6,
            markeredgecolor="black",
            markeredgewidth=theme.LINE,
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
    """A raster at its own resolution, NaN left in the no-data colour of the map."""
    a, _, c, _, e, f = transform
    rows, cols = values.shape
    ax.set_facecolor(theme.PAPER)
    return ax.imshow(
        np.where(np.isfinite(values), values, np.nan),
        cmap=cmap,
        extent=(c, c + a * cols, f + e * rows, f),
        origin="upper",
        interpolation=interpolation,
        zorder=1,
    )


def _shade_on(ax: Axes, values: np.ndarray, transform: tuple, *, grey: bool = False) -> None:
    """The hillshade of the DEM, black-and-white over colours or grey on its own."""
    a, _, c, _, e, f = transform
    rows, cols = values.shape
    light = LightSource(SUN_AZIMUTH, 45.0).hillshade(
        np.where(np.isfinite(values), values, np.nan), vert_exag=3.0, dx=abs(a), dy=abs(e)
    )
    if grey:
        ax.imshow(
            light,
            cmap="gray",
            vmin=0.0,
            vmax=1.0,
            extent=(c, c + a * cols, f + e * rows, f),
            origin="upper",
            interpolation="bilinear",
            zorder=1,
        )
        return
    flat = np.sin(np.radians(45.0))
    shade = np.zeros((*light.shape, 4))
    shade[..., :3] = (light > flat)[..., None]
    shade[..., 3] = np.nan_to_num(np.clip(np.abs(light - flat), 0, 0.45))
    ax.imshow(
        shade,
        extent=(c, c + a * cols, f + e * rows, f),
        origin="upper",
        interpolation="bilinear",
        zorder=2,
    )


def _locator(ax: Axes, site: Site) -> None:
    """A small map of the whole DEM the site was cut from, with the site as a rectangle."""
    routed = site.routed
    left, bottom, right, top = site.bounds
    if routed is None or (right - left) * (top - bottom) > LARGE_SHARE * abs(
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
            edgecolor=theme.COLOURS["outlet"],
            linewidth=1.2,
            zorder=3,
        )
    )
    inset.set_xticks([])
    inset.set_yticks([])
    for spine in inset.spines.values():
        spine.set_linewidth(theme.LINE)


def _geology_on(ax: Axes, site: Site, data: Data) -> None:
    """The geological units as polygons with their names in the legend, or as classes.

    A vector unit is drawn as one patch per polygon, exterior ring and holes together, so a
    unit that fills the hole of another is not painted over. A raster unit is one colour per
    class whatever their number, the no-data colour for the pixels that hold no class, and
    no interpolation (a bilinear blend of class codes invents classes at the edges).
    """
    geology = data.get("geology")
    if geology is None or (geology.features is None and not geology.rasters):
        raise DisplayError(
            "[data.geology] loaded nothing over this domain: add a source to draw the geology",
            code="E700",
        )
    if geology.features is not None:
        units = _geology_units(site, geology)
        handles = []
        for (label, _share, geometry), colour in zip(units, theme.colours(len(units)), strict=True):
            for part in _polygon_parts(geometry):
                ax.add_patch(_polygon_patch(part, colour))
            handles.append(Patch(facecolor=colour, edgecolor="white", label=label))
        ax.set_facecolor(theme.PAPER)
    else:
        raster = geology.rasters[0]
        codes = classes_of(raster)
        keys = sorted(codes)
        if not keys:
            raise DisplayError(
                "the geology raster holds no class over this domain: check its codes and nodata",
                code="E700",
            )
        colours = theme.colours(len(keys))
        cmap = ListedColormap(colours)
        cmap.set_bad(theme.COLOURS["no_data"])  # the pixels with no class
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
        fontsize=theme.SMALL,
        frameon=False,
        title="Geology",
    )


def _polygon_parts(geometry: Any) -> list[Any]:
    """The polygons of a geometry, a single one included."""
    import shapely

    if geometry is None or shapely.is_empty(geometry):
        return []
    if shapely.get_type_id(geometry) == 3:
        return [geometry]
    return [part for part in shapely.get_parts(geometry) if shapely.get_type_id(part) == 3]


def _polygon_patch(poly: Any, colour: str) -> PathPatch:
    """One polygon as a patch of all its rings: the fill leaves the holes out.

    `orient` winds the exterior counter-clockwise and the holes clockwise, the two windings
    the nonzero fill rule of matplotlib needs to cut the holes.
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
        edgecolor="white",
        linewidth=0.4,
        zorder=1,
    )


def _geology_units(site: Site, geology: Loaded) -> list[tuple[str, float, Any]]:
    """The units of the geological map with their share of the catchment, small ones grouped.

    The label is the description of `GeologyLoaded.values` when it has one, else the code.
    The geometry is the whole unit, holes included, the share reads its part inside the
    catchment.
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
    kept = [row for row in shares if row[1] >= SMALL_UNIT_SHARE]
    rest = [row for row in shares if row[1] < SMALL_UNIT_SHARE]
    if rest:
        kept.append(
            (
                "Other",
                sum(r[1] for r in rest),
                shapely.union_all([r[2] for r in rest]),
            )
        )
    return kept


def _raster_units(site: Site, geology: Loaded) -> list[tuple[str, float]]:
    """The classes of a raster geology with their share of the pixels inside the catchment."""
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
    return _grouped(shares)


def _grouped(units: list[tuple[str, float]]) -> list[tuple[str, float]]:
    """The units above the small share, the smaller ones grouped into Other."""
    kept = [row for row in units if row[1] >= SMALL_UNIT_SHARE]
    rest = [row for row in units if row[1] < SMALL_UNIT_SHARE]
    if rest:
        kept.append(("Other", sum(row[1] for row in rest)))
    return kept


def _streams_of(site: Site, data: Data) -> Any:
    """The mapped streams of [data.hydrography], else the network drawn from the DEM."""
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


def records(site: Site, data: Data, variable: Variable, *, width: theme.Width = "double") -> Figure:
    """The records of one variable: one line per record, one panel per record above three.

    A line breaks where the record has no sample for more than 1.5 times its usual step, and
    a record of scattered samples (usual step above three days, or steps all over the place)
    is drawn with dots and no line. The unit is on the axis. The intermittence of the
    streams (`flow_state`, ONDE) draws the state of each visit as a coloured dot; the water
    quality draws one panel per parameter.
    """
    found = _records_of(data, variable)
    if not found:
        raise DisplayError(
            f"no {variable} record is loaded: add a [data.{variable}] source", code="E700"
        )
    if variable == "flow_state":
        return _states_figure(found, width)
    if variable == "water_quality":
        return _quality_figure(found, width)
    return _series_figure(found, variable, width)


def _record_names(found: tuple[Record, ...]) -> list[str]:
    """The legend name of each record: its station id, and its source too when two records
    share one id."""
    ids = [str(r.station_id) for r in found]
    return [
        station if ids.count(station) == 1 else f"{station} ({rec.source})"
        for station, rec in zip(ids, found, strict=True)
    ]


def _series_figure(found: tuple[Record, ...], variable: str, width: theme.Width) -> Figure:
    """One record per line on one panel, or one panel per record above three records."""
    names = _record_names(found)
    unit = next((r.unit for r in found if r.unit), "")
    rows = 1 if len(found) <= 3 else len(found)
    fig, axes = theme.new_figure(width, 0.32 if rows > 1 else 0.5, rows, 1, sharex=True)
    panels = [ax for ax in axes.flat if ax.get_visible()]
    colours = theme.colours(len(found))
    if rows == 1:
        ax = panels[0]
        for rec, name, colour in zip(found, names, colours, strict=True):
            _record_on(ax, rec, colour, name)
        theme.dress(ax, ylabel=_axis_label(variable, unit))
        theme.legend(ax, ncols=2)
        theme.title(ax, variable.replace("_", " ").capitalize())
    else:
        for ax, rec, name, colour in zip(panels, found, names, colours, strict=True):
            _record_on(ax, rec, colour, name)
            theme.dress(ax, ylabel=written_unit(unit) if ax is panels[-1] else "")
            theme.title(ax, name)
        theme.title(panels[0], right=variable.replace("_", " ").capitalize())
        theme.letter(panels)
    return fig


def _record_on(ax: Axes, rec: Record, colour: str, label: str) -> None:
    """One record on an axis: a line that breaks at its gaps, or dots when it is scattered."""
    stamps, values = _series_of_record(rec)
    if _is_scattered(rec):
        ax.plot(
            stamps, values, linestyle="none", marker="o", markersize=3, color=colour, label=label
        )
    else:
        ax.plot(stamps, values, color=colour, linewidth=theme.DATA_LINE, label=label)


def _states_figure(found: tuple[Record, ...], width: theme.Width) -> Figure:
    """The ONDE flow state of each visit as a coloured dot, one panel per record."""
    names = _record_names(found)
    fig, axes = theme.new_figure(width, 0.3, len(found), 1, sharex=True)
    panels = [ax for ax in axes.flat if ax.get_visible()]
    colours = {code: colour for code, _label, colour in ONDE_STATES}
    for ax, rec, name in zip(panels, found, names, strict=True):
        stamps, values = _series_of_record(rec)
        kept = np.isfinite(values)
        ax.scatter(
            np.asarray(stamps)[kept],
            values[kept],
            marker="|",
            s=60,
            linewidths=1.2,
            c=[colours.get(int(v), "#999999") for v in values[kept]],
        )
        ax.set_yticks([code for code, _label, _c in ONDE_STATES])
        ax.set_yticklabels([label for _code, label, _c in ONDE_STATES])
        ax.set_ylim(0.5, 5.5)
        theme.dress(ax, ylabel="flow state" if ax is panels[-1] else "")
        theme.title(ax, name)
    theme.letter(panels)
    return fig


def _quality_figure(found: tuple[Record, ...], width: theme.Width) -> Figure:
    """The water quality, one panel per parameter, one record per line on each panel."""
    names = _record_names(found)
    by_param: dict[str, list[tuple[Record, str]]] = {}
    for rec, name in zip(found, names, strict=True):
        by_param.setdefault(str(rec.variable or "water_quality"), []).append((rec, name))
    fig, axes = theme.new_figure(width, 0.32, len(by_param), 1, sharex=True)
    panels = [ax for ax in axes.flat if ax.get_visible()]
    stations = sorted({str(r.station_id) for r in found})
    colours = dict(zip(stations, theme.colours(len(stations)), strict=True))
    for ax, (param, recs) in zip(panels, by_param.items(), strict=True):
        unit = next((r.unit for r, _ in recs if r.unit), "")
        for rec, name in recs:
            stamps, values = _series_of_record(rec)
            if _is_scattered(rec):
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
                    linewidth=theme.DATA_LINE,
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


def _series_of_record(rec: Record) -> tuple[np.ndarray, np.ndarray]:
    """The stamps and values of a record as (dates, floats), NaN where it has no value, and one
    NaN point inserted at each gap wider than 1.5 times the usual step, so the line breaks there."""
    stamps = pd.to_datetime(np.asarray(rec.stamps)).to_numpy()
    raw = np.asarray(rec.values, dtype=float)
    values = np.where(np.isfinite(raw), raw, np.nan)
    if stamps.size > 1:
        big = np.flatnonzero(np.diff(stamps) > GAP_FACTOR * np.median(np.diff(stamps)))
        if big.size:
            # a NaN at the stamp before the gap: both segments around it are left undrawn
            stamps = np.insert(stamps, big + 1, stamps[big])
            values = np.insert(values, big + 1, np.nan)
    return stamps, values


def _is_scattered(rec: Record) -> bool:
    """Whether a record is scattered samples: a usual step above three days, or gaps all over."""
    stamps = pd.to_datetime(np.asarray(rec.stamps)).to_numpy()
    if stamps.size < 2:
        return True
    steps = np.diff(stamps) / np.timedelta64(1, "D")
    usual = float(np.median(steps))
    if usual > SCATTER_STEP_D:
        return True
    return bool((steps > GAP_FACTOR * usual).mean() > SCATTER_GAP_SHARE)


def _axis_label(variable: str, unit: str) -> str:
    name = variable.replace("_", " ").capitalize()
    return f"{name} ({written_unit(unit)})" if unit else name


# -- the climate ------------------------------------------------------------------------------


def climate_summary(site: Site, data: Data, *, width: theme.Width = "double") -> Figure:
    """The mean precipitation and potential evapotranspiration of each month, in mm/day.

    The totals sit on the right of the title: a yearly total when the twelve months are there,
    else the total over the months the records cover, with their names.
    Both come from the records or the grids of [data.precipitation] and [data.pet], averaged
    over their stations or cells.
    """
    rain = monthly_of(data.get("precipitation"))
    pet = monthly_of(data.get("pet"))
    if rain is None and pet is None:
        raise DisplayError(
            "neither [data.precipitation] nor [data.pet] is loaded: add one to draw the climate",
            code="E700",
        )
    unit = _unit_of(data.get("precipitation")) or _unit_of(data.get("pet")) or "mm/day"
    fig, axes = theme.new_figure(width, 0.45)
    ax = axes[0, 0]
    months = np.arange(1, 13)
    side = 0.0 if rain is None or pet is None else 0.2
    if rain is not None:
        ax.bar(months - side, rain, 0.4, color=theme.COLOURS["recharge"], label="Precipitation")
    if pet is not None:
        ax.bar(months + side, pet, 0.4, color=theme.COLOURS["evapotranspiration"], label="PET")
    totals = ([] if rain is None else [_total_text(rain, "P")]) + (
        [] if pet is None else [_total_text(pet, "PET")]
    )
    theme.title(ax, "Monthly climatology", right="   ".join(totals))
    theme.dress(ax, ylabel=f"Mean daily rate ({unit})", grid=False)
    ax.set_xticks(months)
    ax.set_xticklabels(list(MONTH_LETTERS))
    ax.grid(True, axis="y", color=theme.INK, alpha=0.1, linewidth=0.5)
    ax.set_axisbelow(True)
    theme.legend(ax)
    return fig


def _total_text(monthly: np.ndarray, label: str) -> str:
    """The total of a year from the mean daily rate of each month, in mm.

    A yearly total needs the twelve months; with fewer the text says which months it covers.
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
    """The mean of each month over the series of `loaded`, each with the same weight, in its unit."""
    if loaded is None:
        return None
    series = _series_of(loaded)
    if not series:
        return None
    each = [one.groupby(one.index.month).mean().reindex(range(1, 13)) for one in series]
    mean = pd.concat(each, axis=1).mean(axis=1).to_numpy(dtype=float)
    return None if np.all(np.isnan(mean)) else mean


def yearly_total(monthly: np.ndarray) -> float:
    """The sum over the known months of a mean daily rate, in mm for a rate in mm/day."""
    return float(np.nansum(np.asarray(monthly) * np.asarray(DAYS_OF_MONTH)))


def _series_of(loaded: Loaded) -> list[pd.Series]:
    """Every series of a loaded variable: one per record, one per grid averaged over space."""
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
    """The unit a loaded variable is held in."""
    if loaded is None:
        return ""
    if loaded.records:
        return loaded.records[0].unit
    for grid in loaded.fields:
        return str(grid[next(iter(grid.data_vars))].attrs.get("units", ""))
    return ""


# -- the inventory ----------------------------------------------------------------------------


def stations(site: Site, data: Data) -> pd.DataFrame:
    """One row per station record of every variable: kind, id, name, x, y, first and last
    day, number of values, share missing, source.

    `name` is the parameter of a water-quality record, else the station id. The coordinates
    are in the CRS of the site. The share missing is counted on days for a record sampled once
    a day or more: the days of the span without a finite value over the days of the span.
    A sparser record is irregular and its share is NaN.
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


def _card_rows(site: Site, data: Data) -> list[tuple[str, str]]:
    """The numbers of the card: name, area, altitude, slope, streams, geology, stations, period."""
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
        ("Geology", _geology_row(site, data)),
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


def _geology_row(site: Site, data: Data) -> str:
    """The geology of the card: one wrapped line per unit with its share, and how many units
    are left out. Reads the vector map and the raster classes alike."""
    geology = data.get("geology")
    if geology is None or (geology.features is None and not geology.rasters):
        return "not loaded"
    if geology.features is not None:
        units = [(label, share) for label, share, _geometry in _geology_units(site, geology)]
    else:
        units = _raster_units(site, geology)
    units = _grouped(units)
    lines = []
    for label, share in units[:MAX_CARD_UNITS]:
        lines += textwrap.wrap(f"{label} {share * 100:.0f} %", CARD_WRAP) or [""]
    if len(units) > MAX_CARD_UNITS:
        lines.append(f"and {len(units) - MAX_CARD_UNITS} more units")
    return "\n".join(lines)


def _pixels_in(transform: tuple, shape: tuple[int, int], outline: Any) -> np.ndarray:
    """The pixels of a raster whose centre is inside a polygon."""
    import shapely

    a, _, c, _, e, f = transform
    rows, cols = shape
    x, y = np.meshgrid(c + a * (np.arange(cols) + 0.5), f + e * (np.arange(rows) + 0.5))
    shapely.prepare(outline)
    return shapely.contains_xy(outline, x, y)


# -- the card of a run --------------------------------------------------------------------------


def id_card(run: Run, *, width: theme.Width = "double") -> Figure:
    """The card of a run: the ground with the streams and the outlet beside its numbers.

    The streams are the mapped ones when the run holds them, else the network routed on the
    DEM, and the lakes are drawn too. The table gets the height its rows need whatever the
    shape of the domain.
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
    fig, map_ax, card_ax, fitted = _card_figure(width, _n_lines(rows), (y1 - y0) / (x1 - x0))
    drawn = draw_cells(map_ax, back, ground, how, norm)
    overlay(map_ax, back, ("outline", "streams", "outlet", "lakes"))
    theme.colour_bar(map_ax, drawn, how.title, extend=extend)
    theme.title(map_ax, "Ground")
    _card_on(card_ax, rows, run.name)
    if fitted:
        theme.fit_the_map(fig)
    return theme.signed(fig, run)


def _card_backdrop(run: Run) -> Any:
    """The backdrop of the id card: the observed streams, else the routed network, and the lakes."""
    back = backdrop_of(run)
    if back.streams is None and "stream_network" in run.tables():
        back = backdrop_of(run, streams=run.table("stream_network"))
    return back


def _fact_rows(run: Run) -> list[tuple[str, str]]:
    """Solver, period, steps, cells, layers, K, Sy, thickness, mean recharge, budget error, scores."""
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
    """The mean recharge over the catchment and the run, mm/day."""
    try:
        rate = catchment_recharge(run)
    except HmpError:
        return "-"
    starts, ends, _ = time_bounds_of(run)
    return f"{np.average(rate, weights=ends - starts) * MM_PER_DAY:.4g} mm/day"


def _budget_error_text(run: Run) -> str:
    """The largest closure error of the water over the periods, as the solver gives it."""
    if "mass_balance" not in run.tables():
        return "-"
    balance = run.table("mass_balance")
    water = balance.loc[balance["quantity"] == "water", "percent_error"].abs()
    return f"{water.max():.2g} %" if len(water) else "-"


# -- the small drawings -------------------------------------------------------------------------


def _n_lines(rows: list[tuple[str, str]]) -> int:
    """The lines the card table draws, one per row at least."""
    return sum(str(value).count("\n") + 1 for _label, value in rows)


def _card_figure(
    width: theme.Width, n_lines: int, map_aspect: float
) -> tuple[Figure, Axes, Axes, bool]:
    """A figure with a map and its card table: the table axes is tall enough for its lines.

    Beside the map when the domain is as tall as wide (the figure grows until the table fits),
    under the map when the domain is wide. The last value says whether `theme.fit_the_map` may
    still resize the figure, which it may not when the table sits under the map.
    """
    across = theme.WIDTHS_MM[width] * theme.MM
    table_h = CARD_ROW_IN * n_lines + CARD_TITLE_IN
    if map_aspect >= CARD_MIN_ASPECT:
        fig, axes = theme.new_figure(
            width,
            max(1.0, table_h / across),
            1,
            2,
            gridspec_kw={"width_ratios": [1.7, 1.0]},
        )
        return fig, axes[0, 0], axes[0, 1], True
    map_h = across * map_aspect
    fig, axes = theme.new_figure(
        width,
        (map_h + table_h) / (2.0 * across),
        2,
        1,
        gridspec_kw={"height_ratios": [map_h, table_h]},
    )
    return fig, axes[0, 0], axes[1, 0], False


def _card_on(ax: Axes, rows: list[tuple[str, str]], title: str) -> None:
    """A two-column table of (label, value) rows beside or under a map, one share of the height
    per line a value wraps to."""
    ax.set_axis_off()
    ax.set_title(title, loc="left", fontsize=theme.TITLE, pad=4)
    total = _n_lines(rows) or 1
    y = 0.98
    for label, value in rows:
        share = 0.96 * (str(value).count("\n") + 1) / total
        ax.text(
            0.0, y, label, transform=ax.transAxes, va="top", fontsize=theme.TEXT, fontweight="bold"
        )
        ax.text(0.52, y, str(value), transform=ax.transAxes, va="top", fontsize=theme.TEXT)
        y -= share


def _records_of(data: Data, variable: str) -> tuple[Record, ...]:
    loaded = data.get(variable)
    return loaded.records if loaded is not None else ()


def _xy_in(site: Site, rec: Record) -> tuple[float, float] | None:
    """The (x, y) of a record in the CRS of the site, None when it has none."""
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
    (1, "Dry", "#800000"),
    (2, "Invisible", "#FF9800"),
    (3, "Low", "#7AFF7D"),
    (4, "Acceptable", "#007DFF"),
    (5, "Visible", "#000080"),
)
"""The ONDE flow states, 1 dry to 5 visible flow, with their colours."""

LARGE_SHARE = 0.5
"""A site that covers more than this share of its DEM has no locator."""

SMALL_UNIT_SHARE = 0.02
"""A geological unit below this share of the catchment is grouped into Other."""

MONTH_LETTERS = "JFMAMJJASOND"
"""The twelve month letters of the climate figure."""

MONTH_NAMES = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
"""The month names of the climate title when the records cover only some of them."""

DAYS_OF_MONTH = (31.0, 28.25, 31.0, 30.0, 31.0, 30.0, 31.0, 31.0, 30.0, 31.0, 30.0, 31.0)
"""The days of each month of a mean year, for the yearly totals of the climate figure."""

GAP_FACTOR = 1.5
"""A record has a gap where it holds no sample for more than this times its usual step."""

SCATTER_STEP_D = 3.0
"""A record whose usual step is above this many days is a scatter of samples, drawn with dots."""

SCATTER_GAP_SHARE = 0.25
"""A record whose gaps above the usual step make more than this share of its steps is scattered."""

CARD_WRAP = 20
"""The characters per line of a card value, at 8 points in the narrow column of a card."""

MAX_CARD_UNITS = 4
"""The geological units the card lists, the ones left out are counted on their line."""

CARD_ROW_IN = 0.22
"""The inches one line of the card table needs at 8 points, padding included."""

CARD_TITLE_IN = 0.3
"""The inches the title of the card table needs."""

CARD_MIN_ASPECT = 1.0
"""Below this height over width of the domain, the card table goes under the map instead of beside it."""

FIGURES = {"id_card": id_card}
"""The figures of this family that take a run; the others are functions a script calls."""
