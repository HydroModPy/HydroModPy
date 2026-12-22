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

from .theme import COLOURS, LINE, PAPER, scale_bar
from .zones import zone_cells, zone_of


@dataclass(frozen=True)
class Backdrop:
    """What may lie under or over the values of a map. A part that is None is not known."""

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
    """The backdrop of a run at one saved period, with what its `overlays` read and nothing else."""
    return Backdrop(**_of_run(run, overlays, period))


def _of_run(run: Run, overlays: Collection[str], period: int) -> dict[str, Any]:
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
    """The followed points and the gauges of a run: name, x, y."""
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

SUN_AZIMUTH, SUN_ALTITUDE = 315.0, 45.0  # degrees, the north-west light of topographic maps
RELIEF_PIXELS = 600  # pixels of the shade along the longest side of the map
RELIEF_EXAGGERATION = 3.0  # the relief of a lowland catchment is flat, so its slopes are raised


def relief(ax: Axes, back: Backdrop) -> None:
    """Shade the slopes turned away from the sun, over the colours of the map.

    The shade is black or white, more opaque as the slope is steeper, so a flat ground keeps its
    colour. The altitude is interpolated between the centres of the cells.
    """
    from scipy.interpolate import griddata

    keep = back.active & np.isfinite(back.ground)
    points = back.grid.centres[keep]
    if len(points) < 16 or np.ptp(points, axis=0).min() == 0:
        return  # one row of cells has no relief to shade
    low, high = points.min(axis=0), points.max(axis=0)
    step = (high - low).max() / RELIEF_PIXELS
    x, y = np.arange(low[0], high[0], step), np.arange(low[1], high[1], step)
    altitude = griddata(points, back.ground[keep], tuple(np.meshgrid(x, y)), method="linear")
    light = LightSource(SUN_AZIMUTH, SUN_ALTITUDE).hillshade(
        altitude, vert_exag=RELIEF_EXAGGERATION, dx=step, dy=step
    )
    flat = np.sin(np.radians(SUN_ALTITUDE))
    shade = np.zeros((*light.shape, 4))
    shade[..., :3] = (light > flat)[..., None]
    shade[..., 3] = np.nan_to_num(np.clip(np.abs(light - flat), 0, 0.45))
    ax.imshow(
        shade, extent=(x[0], x[-1], y[0], y[-1]), origin="lower", interpolation="bilinear", zorder=2
    )


def mesh(ax: Axes, back: Backdrop) -> None:
    """The edges of the cells, thin enough to see the colours of a fine mesh."""
    rings = [back.grid.vertices[c[c >= 0]] for c in back.grid.cells[back.active]]
    ax.add_collection(
        PolyCollection(
            rings, facecolor="none", edgecolor="black", linewidth=0.15, alpha=0.5, zorder=4
        )
    )


def outline(ax: Axes, back: Backdrop) -> None:
    """The limit of the catchment."""
    lines_on(ax, back.outline.boundary, COLOURS["outline"], 2.5 * LINE)


def streams(ax: Axes, back: Backdrop) -> None:
    """The mapped streams, on a white edge that keeps them apart from the colours below."""
    lines_on(ax, back.streams.geometry.union_all(), COLOURS["streams"], 1.6 * LINE, halo=True)


def outlet(ax: Axes, back: Backdrop) -> None:
    """The outlet of the catchment."""
    ax.plot(*back.outlet, "v", color=COLOURS["outlet"], markersize=5, markeredgecolor="black",
            markeredgewidth=LINE, zorder=12)  # fmt: skip


def stations(ax: Axes, back: Backdrop) -> None:
    """The gauges and the followed points, with their names."""
    for name, x, y in back.stations.itertuples(index=False):
        ax.plot(x, y, "o", color=COLOURS["station"], markersize=4, markeredgecolor="black",
                markeredgewidth=LINE, zorder=12)  # fmt: skip
        ax.annotate(str(name), (x, y), (3, 3), textcoords="offset points", fontsize=6, zorder=13,
                    path_effects=[withStroke(linewidth=2, foreground=PAPER)])  # fmt: skip


def wells(ax: Axes, back: Backdrop) -> None:
    """The cells a well pumps or injects in."""
    ax.plot(*back.grid.centres[back.wells].T, "s", color=COLOURS["well"], markersize=4,
            markeredgecolor="black", markeredgewidth=LINE, zorder=12)  # fmt: skip


def lakes(ax: Axes, back: Backdrop) -> None:
    """The cells of the lakes."""
    _cells(ax, back, back.lakes, COLOURS["lake"])


def barriers(ax: Axes, back: Backdrop) -> None:
    """The mesh edges the walls follow."""
    ax.add_collection(
        LineCollection(
            back.grid.vertices[back.barriers], color=COLOURS["barrier"], linewidth=1.5, zorder=8
        )
    )


def seepage(ax: Axes, back: Backdrop) -> None:
    """The cells where the water table reaches the ground, in black."""
    _cells(ax, back, back.seepage, "black")


def paths(ax: Axes, back: Backdrop) -> None:
    """The paths of the particles."""
    ax.add_collection(
        LineCollection(back.paths, color=COLOURS["pathline"], linewidth=0.3, alpha=0.7, zorder=6)
    )


def _cells(ax: Axes, back: Backdrop, chosen: np.ndarray, colour: str) -> None:
    rings = [back.grid.vertices[c[c >= 0]] for c in back.grid.cells[chosen & back.active]]
    ax.add_collection(PolyCollection(rings, facecolor=colour, edgecolor="none", zorder=5))


def lines_on(ax: Axes, geometry: Any, colour: str, width: float, *, halo: bool = False) -> None:
    """A line geometry as segments, on a white edge when it lies over colours."""
    import shapely

    parts = [shapely.get_coordinates(p) for p in shapely.get_parts(geometry)]
    effects = [withStroke(linewidth=2.2 * width, foreground=PAPER)] if halo else None
    ax.add_collection(
        LineCollection(parts, color=colour, linewidth=width, zorder=9, path_effects=effects)
    )


def outline_of(grid: Grid, chosen: np.ndarray) -> Any:
    """The outline of some cells, one polygon or several."""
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
    for name in names or ():
        if name not in OVERLAYS:
            raise DisplayError(f"no overlay {name!r}{nearest(name, OVERLAYS)}", code="E701")
    return names


KNOWN_OVERLAYS = AfterValidator(_known)
"""The check of an option that names overlays, before the solve."""


def overlay(ax: Axes, back: Backdrop, names: Collection[str]) -> None:
    """Draw some overlays, then the scale bar. A part the backdrop does not hold is left out."""
    for name in _known(names):
        draw, part = OVERLAYS[name]
        held = getattr(back, part)
        if held is not None and not (hasattr(held, "__len__") and len(held) == 0):
            draw(ax, back)
    scale_bar(ax)
