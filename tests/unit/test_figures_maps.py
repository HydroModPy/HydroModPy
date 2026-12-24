"""The words of a map: the name of its period, and a title that never runs into it."""

from __future__ import annotations

import dataclasses
import io
from types import SimpleNamespace

import geopandas as gpd
import numpy as np
import pandas as pd
import pytest
import shapely
import xarray as xr
from matplotlib.contour import ContourSet
from matplotlib.text import Text

from hydromodpy.figures import theme
from hydromodpy.figures.backdrop import OVERLAYS, backdrop_of, overlay
from hydromodpy.figures.maps import draw_cells, map, period_name
from hydromodpy.figures.quantities import shown, written_unit
from hydromodpy.grid import Grid
from hydromodpy.mesh.regular import quad_grid
from tests.unit.run_folders import make_run

NAMES = [
    ("2002-10-01", "2002-11-01", 1, "October 2002"),
    ("2002-10-15", "2002-10-16", 1, "2002-10-15"),
    ("2000-01-01", "2001-01-01", 1, "2000"),
    ("2000-01-01", "2003-01-01", 1, "2000 to 2002"),
    ("2002-10-01", "2002-10-11", 1, "2002-10-01 to 2002-10-10"),
    ("2002-10-15T06", "2002-10-15T07", 1, "2002-10-15 06:00"),
    ("1970-01-01", "1970-01-02", 0, "steady state"),
]


@pytest.mark.parametrize(("start", "end", "dated", "name"), NAMES)
def test_a_period_has_the_name_a_reader_gives_it(start, end, dated, name):
    bounds = np.array([[start, end]], dtype="datetime64[s]")
    data = xr.Dataset({"time_bounds": (("time", "nv"), bounds)}, attrs={"dated": dated})
    assert period_name(SimpleNamespace(dataset=lambda: data), 0) == name


@pytest.mark.parametrize("right", ["October 2002", "2002-10-01 to 2002-10-10, 12 of 20 wells"])
def test_the_two_titles_of_a_panel_never_overlap(right):
    fig, axes = theme.new_figure("single", 0.8)
    ax = axes[0, 0]
    theme.title(ax, "Water-table altitude (m)", right)
    fig.canvas.draw()
    texts = {text.get_text(): text for text in ax.findobj(Text) if text.get_text()}
    drawn = next(text for said, text in texts.items() if said.startswith(right))
    held, box = texts["Water-table altitude (m)"].get_window_extent(), drawn.get_window_extent()
    if drawn.get_text().endswith("\n"):  # it moved up by one line
        assert box.y1 > held.y1
    else:
        assert box.x0 > held.x1


def small_grid() -> Grid:
    vertices, cells = quad_grid(5, 5, 10.0, 10.0, 0.0, 0.0)
    return Grid(
        vertices=vertices,
        cells=cells,
        centres=vertices[cells].mean(axis=1),
        engine="regular",
        shape=(5, 5),
        crs="EPSG:2154",
        center_kind="cell_center",
    )


def test_every_overlay_is_drawn():
    """A part of its own shape for each: the paths have not the same number of points."""
    grid = small_grid()
    some = np.arange(grid.n_cells) < 2
    known = {
        "ground": grid.centres[:, 0],
        "outline": shapely.box(0, 0, 20, 20),
        "streams": gpd.GeoDataFrame(geometry=[shapely.LineString([(0, 0), (20, 20)])]),
        "outlet": (5.0, 5.0),
        "stations": pd.DataFrame({"name": ["Q1"], "x": [5.0], "y": [5.0]}),
        "wells": some,
        "lakes": some,
        "seepage": some,
        "barriers": np.array([[0, 1]]),
        "paths": [np.zeros((2, 2)), np.ones((3, 2))],
    }
    back = backdrop_of(grid, **known)
    ax = theme.new_figure()[1][0, 0]
    scale_bar_only = len(ax.get_children())
    overlay(ax, back, ())
    scale_bar_only = len(ax.get_children()) - scale_bar_only
    for name in OVERLAYS:
        before = len(ax.get_children())
        overlay(ax, back, (name,))
        assert len(ax.get_children()) > before + scale_bar_only, name


def test_a_number_in_a_formula_is_no_power():
    assert written_unit("mg(NO3)/L") == "mg(NO$_3$) L$^{-1}$"
    assert written_unit("m3/s") == "m$^3$ s$^{-1}$"


def test_contours_go_around_the_cells_without_a_value():
    """An inactive cell and a dry one have no value to draw a contour through."""
    grid = small_grid()
    active = np.arange(grid.n_cells) > 1
    values = np.where(np.arange(grid.n_cells) == 7, np.nan, grid.centres[:, 0])
    back = dataclasses.replace(backdrop_of(grid, ground=grid.centres[:, 0]), active=active)
    fig, axes = theme.new_figure()
    draw_cells(axes[0, 0], back, values, shown("water_table_altitude"), None, contours=True)
    fig.canvas.draw()
    assert any(isinstance(child, ContourSet) for child in axes[0, 0].get_children())


def test_the_overlays_of_a_fixed_field_follow_the_date(scratch):
    """The ground does not change, the seepage drawn on it is the one of the date asked."""
    run = make_run(scratch / "ground")
    mask = run.field("seepage_mask").values
    assert (mask[0] != mask[-1]).any()

    def drawn(time):
        out = io.BytesIO()
        fig = map(run, "ground_altitude", time=time, overlays=("seepage",))
        fig.savefig(out, format="rgba")
        return out.getvalue()

    assert drawn("first") == drawn("first") != drawn("last")
