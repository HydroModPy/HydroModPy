"""What a map is drawn on: the mesh, the relief, the catchment, the streams, the stations, the wells.

A run on disk and a Model that is not solved yet give the same `Backdrop`, so the same map shows the
result of a run or the arrays a script is about to solve. An overlay is a function of `OVERLAYS` that
draws one part of the backdrop on the axes of a map.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, field
from typing import Any

import numpy as np
from matplotlib.axes import Axes
from matplotlib.collections import LineCollection, PolyCollection
from matplotlib.colors import LightSource
from matplotlib.patheffects import withStroke
from pydantic import AfterValidator

from hydromodpy.errors import DisplayError, nearest
from hydromodpy.grid import Grid, cell_polygons
from hydromodpy.model import Model
from hydromodpy.runs.run import Run

from .theme import Style, scale_bar, style_of
from .zones import zone_cells, zone_of


@dataclass(frozen=True)
class Backdrop:
    """What may lie under or over the values of a map. A part that is None is not known.

    Parameters
    ----------
    grid : Grid
        Mesh of the map.
    active : np.ndarray
        (n,) bool, the cells of the model.
    ground : np.ndarray | None, optional
        (n,) altitude of the ground at each cell, in m.
    outline : Any, optional
        Shapely polygon of the cells that drain to the outlet.
    streams : Any, optional
        Mapped streams (GeoDataFrame).
    outlet : tuple[float, float] | None, optional
        (x, y) of the outlet, in m.
    stations : Any, optional
        DataFrame of the stations, with columns name, x, y.
    wells : np.ndarray | None, optional
        (n,) bool, the cells a well pumps or injects in.
    lakes : np.ndarray | None, optional
        (n,) bool, the cells of the lakes.
    barriers : np.ndarray | None, optional
        (m, 2) nodes of each mesh edge a wall follows.
    seepage : np.ndarray | None, optional
        (n,) bool, the seepage cells at the time of the map.
    paths : list[np.ndarray], optional
        One (k, 2) array of points per particle.
    """

    grid: Grid
    active: np.ndarray  # (n,) bool, the cells of the model
    ground: np.ndarray | None = None  # (n,) altitude, m
    outline: Any = None  # the cells that drain to the outlet, a shapely polygon
    streams: Any = None  # mapped streams, a GeoDataFrame
    outlet: tuple[float, float] | None = None
    stations: Any = None  # DataFrame of name, x, y
    wells: np.ndarray | None = None  # (n,) bool
    lakes: np.ndarray | None = None  # (n,) bool
    barriers: np.ndarray | None = None  # (m, 2) nodes of each mesh edge a wall follows
    seepage: np.ndarray | None = None  # (n,) bool, at the time of the map
    paths: list[np.ndarray] = field(default_factory=list)  # (k, 2) points of each particle


# -- where it comes from ----------------------------------------------------------------------


def backdrop_of(where: Run | Model | Grid | Backdrop, **known: Any) -> Backdrop:
    """The backdrop of a run, of a Model or of a mesh alone, with the parts a script `known` gives.

    A Model holds no outline and no mapped stream: `backdrop_of(model, outline=site.outline,
    streams=lines, outlet=site.outlet)`.

    Parameters
    ----------
    where : Run | Model | Grid | Backdrop
        Source of the parts, a run, a Model, a mesh or a backdrop.
    **known : Any
        Attributes of `figures.backdrop.Backdrop` given by the caller, which replace the ones read
        from `where`.

    Returns
    -------
    Backdrop
        The backdrop. A part that is None is not known.
    """
    if isinstance(where, Backdrop):
        return Backdrop(**{**vars(where), **known})
    if isinstance(where, Run):
        return Backdrop(**{**_of_run(where, OVERLAYS, period=-1), **known})
    if isinstance(where, Model):
        active = (np.asarray(where.column.idomain) > 0).any(axis=0)
        lakes = np.zeros(where.grid.n_cells, bool)
        for lake in where.lakes:
            lakes[lake.cells] = True
        found = {"ground": where.ground, "active": active, "lakes": lakes if lakes.any() else None}
        return Backdrop(**({"grid": where.grid} | found | known))
    return Backdrop(**({"grid": where, "active": np.ones(where.n_cells, bool)} | known))


def backdrop_at(run: Run, overlays: Collection[str], period: int) -> Backdrop:
    """The backdrop of a run at one saved period, with what its `overlays` read and nothing else.

    Parameters
    ----------
    run : Run
        Run folder, read on demand.
    overlays : Collection[str]
        Names of the overlays to prepare, keys of `figures.backdrop.OVERLAYS`.
    period : int
        Rank of the saved period, read for the wells and the seepage.

    Returns
    -------
    Backdrop
        The backdrop of the run at this period.
    """
    return Backdrop(**_of_run(run, overlays, period))


def _of_run(run: Run, overlays: Collection[str], period: int) -> dict[str, Any]:
    """Read the parts of the backdrop of a run.

    Parameters
    ----------
    run : Run
        Run folder, read on demand.
    overlays : Collection[str]
        Names of the overlays to prepare, keys of `figures.backdrop.OVERLAYS`.
    period : int
        Rank of the saved period, -1 for the last one, read for the wells and the seepage.

    Returns
    -------
    dict[str, Any]
        Arguments of `figures.backdrop.Backdrop` by name.
    """
    data, tables = run.dataset(), run.tables()
    found: dict[str, Any] = {
        "grid": run.grid(),
        "active": (run.field("cell_activity").values > 0).any(axis=0),
        "ground": run.field("ground_altitude").values.astype(float),
    }
    if zone_of(run) == "catchment":
        found["outline"] = outline_of(run.grid(), zone_cells(run))
    if "streams" in overlays and "stream_network_observed" in tables:
        found["streams"] = run.table("stream_network_observed")
    if "outlet" in overlays and "descent_receiver" in data:
        face = data["descent_receiver"].attrs.get("outlet_face")
        if face is not None:
            found["outlet"] = (float(data["face_x"][int(face)]), float(data["face_y"][int(face)]))
    if "stations" in overlays:
        found["stations"] = _stations(run)
    if "wells" in overlays and "budget_well" in data:
        pumped = run.field("budget_well").isel(time=period).values
        found["wells"] = (np.nan_to_num(pumped) != 0).any(axis=0)
    if "lakes" in overlays and "open_water" in data:
        found["lakes"] = data["open_water"].values.astype(bool)
    if "barriers" in overlays and "line_edges" in tables:
        rows = run.table("line_edges")
        rows = rows[rows["family"].str.contains("wall|barrier")]
        found["barriers"] = rows[["node_a", "node_b"]].to_numpy(int)
    if "seepage" in overlays:
        found["seepage"] = run.field("seepage_mask").isel(time=period).values == 1
    if "paths" in overlays and "particle_tracks" in tables:
        rows = run.table("particle_tracks").sort_values(["transport", "particle", "step"])
        found["paths"] = [
            one[["x", "y"]].to_numpy() for _, one in rows.groupby(["transport", "particle"])
        ]
    return found


def _stations(run: Run) -> Any:
    """The followed points and the gauges of a run: name, x, y.

    Parameters
    ----------
    run : Run
        Run folder, read on demand.

    Returns
    -------
    Any
        DataFrame with columns name, x, y, one row per name, or None when the run has no such table.
    """
    import pandas as pd

    held = [
        run.table(name)[["station_id", "x", "y"]].drop_duplicates()
        for name in ("stations", "records")
        if name in run.tables()
    ]
    if not held:
        return None
    rows = pd.concat(held).rename(columns={"station_id": "name"})
    return rows.dropna(subset=["x", "y"]).drop_duplicates("name")


# -- what is drawn ----------------------------------------------------------------------------


def shade_of(
    altitude: np.ndarray, dx: float, dy: float, style: Style, *, grey: bool = False
) -> np.ndarray:
    """The hillshade of a raster of altitudes: grey levels, or black and white over colours.

    The second is (rows, columns, 4): black on the slopes turned away from the sun, white on the
    others, more opaque as the slope is steeper, so a flat ground keeps its colour.

    Parameters
    ----------
    altitude : np.ndarray
        Raster of altitudes, (rows, columns), in m. Set in `figures.backdrop.relief` or
        `figures.site._shade_on`.
    dx : float
        Width of a pixel along x, in m. Set in `figures.backdrop.relief` or
        `figures.site._shade_on`.
    dy : float
        Height of a pixel along y, in m. Set in `figures.backdrop.relief` or
        `figures.site._shade_on`.
    style : Style
        Look shared by every figure, the keys of `[figures.style]`. From `figures.theme.style_of`.
    grey : bool, optional
        True to return the grey levels of the light source.

    Returns
    -------
    np.ndarray
        Grey levels (rows, columns), or else black and white with opacity (rows, columns, 4).
    """
    light = LightSource(style.sun_azimuth, style.sun_altitude).hillshade(
        altitude, vert_exag=style.relief_exaggeration, dx=dx, dy=dy
    )
    if grey:
        return light
    flat = np.sin(np.radians(style.sun_altitude))
    shade = np.zeros((*light.shape, 4))
    shade[..., :3] = (light > flat)[..., None]
    shade[..., 3] = np.nan_to_num(np.clip(np.abs(light - flat), 0, style.relief_opacity))
    return shade


def relief(ax: Axes, back: Backdrop) -> None:
    """Shade the slopes turned away from the sun, over the colours of the map.

    The shade is black or white, more opaque as the slope is steeper, so a flat ground keeps its
    colour. The altitude is interpolated between the centres of the cells.

    Parameters
    ----------
    ax : Axes
        Axes of the map.
    back : Backdrop
        Backdrop of the map, from `figures.backdrop.backdrop_of` or `figures.backdrop.backdrop_at`.
    """
    from scipy.interpolate import griddata

    style = style_of(ax)
    keep = back.active & np.isfinite(back.ground)
    points = back.grid.centres[keep]
    if len(points) < 16 or np.ptp(points, axis=0).min() == 0:
        return  # one row of cells has no relief to shade
    low, high = points.min(axis=0), points.max(axis=0)
    step = (high - low).max() / style.relief_pixels
    x, y = np.arange(low[0], high[0], step), np.arange(low[1], high[1], step)
    altitude = griddata(points, back.ground[keep], tuple(np.meshgrid(x, y)), method="linear")
    shade = shade_of(altitude, step, step, style)
    ax.imshow(
        shade, extent=(x[0], x[-1], y[0], y[-1]), origin="lower", interpolation="bilinear", zorder=2
    )


def mesh(ax: Axes, back: Backdrop) -> None:
    """The edges of the cells, thin enough to see the colours of a fine mesh.

    Parameters
    ----------
    ax : Axes
        Axes of the map.
    back : Backdrop
        Backdrop of the map, from `figures.backdrop.backdrop_of` or `figures.backdrop.backdrop_at`.
    """
    rings = [back.grid.vertices[c[c >= 0]] for c in back.grid.cells[back.active]]
    ax.add_collection(
        PolyCollection(
            rings,
            facecolor="none",
            edgecolor=style_of(ax).colours.ink,
            linewidth=0.15,
            alpha=0.5,
            zorder=4,
        )
    )


def outline(ax: Axes, back: Backdrop) -> None:
    """The limit of the catchment.

    Parameters
    ----------
    ax : Axes
        Axes of the map.
    back : Backdrop
        Backdrop of the map, from `figures.backdrop.backdrop_of` or `figures.backdrop.backdrop_at`.
    """
    style = style_of(ax)
    lines_on(ax, back.outline.boundary, style.colours.outline, 2.5 * style.line_width)


def streams(ax: Axes, back: Backdrop) -> None:
    """The mapped streams, on a white edge that keeps them apart from the colours below.

    Parameters
    ----------
    ax : Axes
        Axes of the map.
    back : Backdrop
        Backdrop of the map, from `figures.backdrop.backdrop_of` or `figures.backdrop.backdrop_at`.
    """
    style = style_of(ax)
    width = 1.6 * style.line_width
    lines_on(ax, back.streams.geometry.union_all(), style.colours.streams, width, halo=True)


def outlet(ax: Axes, back: Backdrop) -> None:
    """The outlet of the catchment.

    Parameters
    ----------
    ax : Axes
        Axes of the map.
    back : Backdrop
        Backdrop of the map, from `figures.backdrop.backdrop_of` or `figures.backdrop.backdrop_at`.
    """
    style = style_of(ax)
    ax.plot(*back.outlet, "v", color=style.colours.outlet, markersize=5,
            markeredgecolor=style.colours.ink, markeredgewidth=style.line_width, zorder=12)  # fmt: skip


def stations(ax: Axes, back: Backdrop) -> None:
    """The gauges and the followed points, with their names.

    Parameters
    ----------
    ax : Axes
        Axes of the map.
    back : Backdrop
        Backdrop of the map, from `figures.backdrop.backdrop_of` or `figures.backdrop.backdrop_at`.
    """
    style = style_of(ax)
    halo = [withStroke(linewidth=2, foreground=style.colours.paper)]
    for name, x, y in back.stations.itertuples(index=False):
        ax.plot(x, y, "o", color=style.colours.station, markersize=4,
                markeredgecolor=style.colours.ink, markeredgewidth=style.line_width, zorder=12)  # fmt: skip
        ax.annotate(str(name), (x, y), (3, 3), textcoords="offset points",
                    fontsize=style.name_size, zorder=13, path_effects=halo)  # fmt: skip


def wells(ax: Axes, back: Backdrop) -> None:
    """The cells a well pumps or injects in.

    Parameters
    ----------
    ax : Axes
        Axes of the map.
    back : Backdrop
        Backdrop of the map, from `figures.backdrop.backdrop_of` or `figures.backdrop.backdrop_at`.
    """
    style = style_of(ax)
    ax.plot(*back.grid.centres[back.wells].T, "s", color=style.colours.well, markersize=4,
            markeredgecolor=style.colours.ink, markeredgewidth=style.line_width, zorder=12)  # fmt: skip


def lakes(ax: Axes, back: Backdrop) -> None:
    """The cells of the lakes.

    Parameters
    ----------
    ax : Axes
        Axes of the map.
    back : Backdrop
        Backdrop of the map, from `figures.backdrop.backdrop_of` or `figures.backdrop.backdrop_at`.
    """
    _cells(ax, back, back.lakes, style_of(ax).colours.lake)


def barriers(ax: Axes, back: Backdrop) -> None:
    """The mesh edges the walls follow.

    Parameters
    ----------
    ax : Axes
        Axes of the map.
    back : Backdrop
        Backdrop of the map, from `figures.backdrop.backdrop_of` or `figures.backdrop.backdrop_at`.
    """
    ax.add_collection(
        LineCollection(
            back.grid.vertices[back.barriers],
            color=style_of(ax).colours.barrier,
            linewidth=1.5,
            zorder=8,
        )
    )


def seepage(ax: Axes, back: Backdrop) -> None:
    """The cells where the water table reaches the ground, in black by default.

    Parameters
    ----------
    ax : Axes
        Axes of the map.
    back : Backdrop
        Backdrop of the map, from `figures.backdrop.backdrop_of` or `figures.backdrop.backdrop_at`.
    """
    _cells(ax, back, back.seepage, style_of(ax).colours.seepage_cells)


def paths(ax: Axes, back: Backdrop) -> None:
    """The paths of the particles.

    Parameters
    ----------
    ax : Axes
        Axes of the map.
    back : Backdrop
        Backdrop of the map, from `figures.backdrop.backdrop_of` or `figures.backdrop.backdrop_at`.
    """
    ax.add_collection(
        LineCollection(
            back.paths, color=style_of(ax).colours.pathline, linewidth=0.3, alpha=0.7, zorder=6
        )
    )


def _cells(ax: Axes, back: Backdrop, chosen: np.ndarray, colour: str) -> None:
    """Fill some cells of the map with one colour.

    Parameters
    ----------
    ax : Axes
        Axes of the map.
    back : Backdrop
        Backdrop of the map, from `figures.backdrop.backdrop_of` or `figures.backdrop.backdrop_at`.
    chosen : np.ndarray
        (n,) bool, the cells to fill. Only the active ones are drawn. From `Backdrop.lakes` or
        `Backdrop.seepage`.
    colour : str
        Fill colour.
    """
    rings = [back.grid.vertices[c[c >= 0]] for c in back.grid.cells[chosen & back.active]]
    ax.add_collection(PolyCollection(rings, facecolor=colour, edgecolor="none", zorder=5))


def lines_on(ax: Axes, geometry: Any, colour: str, width: float, *, halo: bool = False) -> None:
    """A line geometry as segments, on a white edge when it lies over colours.

    Parameters
    ----------
    ax : Axes
        Axes of the map.
    geometry : Any
        Shapely line geometry, one part or several, in the coordinates of the axes.
    colour : str
        Line colour.
    width : float
        Line width in points.
    halo : bool, optional
        True to add an edge in the colour of the paper.
    """
    import shapely

    parts = [shapely.get_coordinates(p) for p in shapely.get_parts(geometry)]
    paper = style_of(ax).colours.paper
    effects = [withStroke(linewidth=2.2 * width, foreground=paper)] if halo else None
    ax.add_collection(
        LineCollection(parts, color=colour, linewidth=width, zorder=9, path_effects=effects)
    )


def outline_of(grid: Grid, chosen: np.ndarray) -> Any:
    """The outline of some cells, one polygon or several.

    Parameters
    ----------
    grid : Grid
        Mesh of the cells, from `runs.run.Run.grid`.
    chosen : np.ndarray
        (n,) bool, the cells to outline, from `figures.zones.zone_cells`.

    Returns
    -------
    Any
        Union of the chosen cells, a shapely polygon or multipolygon.
    """
    import shapely

    return shapely.union_all(cell_polygons(grid.vertices, grid.cells[chosen]))


OVERLAYS = {
    # name: (the function, the part of the backdrop it needs)
    "relief": (relief, "ground"),
    "mesh": (mesh, "grid"),
    "outline": (outline, "outline"),
    "streams": (streams, "streams"),
    "outlet": (outlet, "outlet"),
    "stations": (stations, "stations"),
    "wells": (wells, "wells"),
    "lakes": (lakes, "lakes"),
    "barriers": (barriers, "barriers"),
    "seepage": (seepage, "seepage"),
    "paths": (paths, "paths"),
}
"""What a map may draw over its values."""


def _known(names: Collection[str] | None) -> Collection[str] | None:
    """Refuse a name that is no overlay.

    Parameters
    ----------
    names : Collection[str] | None
        Overlay names, None for none.

    Returns
    -------
    Collection[str] | None
        The same names.

    Raises
    ------
    DisplayError
        When a name is not a key of `figures.backdrop.OVERLAYS`.
    """
    for name in names or ():
        if name not in OVERLAYS:
            raise DisplayError(f"no overlay {name!r}{nearest(name, OVERLAYS)}", code="E701")
    return names


KNOWN_OVERLAYS = AfterValidator(_known)
"""The check of an option that names overlays, before the solve."""


def overlay(ax: Axes, back: Backdrop, names: Collection[str]) -> None:
    """Draw some overlays, then the scale bar. A part the backdrop does not hold is left out.

    Parameters
    ----------
    ax : Axes
        Axes of the map.
    back : Backdrop
        Backdrop of the map, from `figures.backdrop.backdrop_of` or `figures.backdrop.backdrop_at`.
    names : Collection[str]
        Overlays to draw, in this order, keys of `figures.backdrop.OVERLAYS`.
    """
    for name in _known(names):
        draw, part = OVERLAYS[name]
        held = getattr(back, part)
        if held is not None and not (hasattr(held, "__len__") and len(held) == 0):
            draw(ax, back)
    scale_bar(ax)
