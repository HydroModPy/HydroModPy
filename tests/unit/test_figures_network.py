"""Unit tests for `hydromodpy.figures.networks`: stream network maps, heads and flow directions.

Tests run on the small sealed 5 x 4 run of `test_derive.make_derive_run` (20 cells, 12 monthly
periods of 2002, southward ground, mapped line along column 3, open water on cell 11). Numbers
are verified against `runs/network.py` and hand calculations, then each figure is drawn and
checked on its axes, labels, titles, drawn values and refusals.
"""

from __future__ import annotations

import inspect
from pathlib import Path
from typing import Annotated, get_args, get_origin

import geopandas as gpd
import numpy as np
import pytest
from pydantic import Field, create_model
from shapely.geometry import LineString

from hydromodpy.errors import DisplayError
from hydromodpy.figures.networks import (
    FIGURES,
    _binned_arrows,
    flow_directions,
    network,
    observed_network_heads,
)
from hydromodpy.options import Options
from hydromodpy.runs.network import network_criterion
from hydromodpy.runs.run import Run
from hydromodpy.runs.run import open as open_run
from hydromodpy.runs.zarr_store import write_layer
from tests.unit.test_derive import AXIS, N_CELLS, make_derive_run


@pytest.fixture
def run(scratch: Path) -> Run:
    """12-month run releasing on column 3 during the 6 odd months of 2002."""
    return make_derive_run(scratch, seasonal=True, release_axis=True)


def _with_shifted_map(
    scratch: Path, name: str = "shifted", line=((25.0, 45.0), (25.0, 5.0))
) -> Run:
    """Copy of the bench run whose mapped line sits on column 2 instead of column 3."""
    made = make_derive_run(scratch, name=name, seasonal=True, release_axis=True)
    shifted = gpd.GeoDataFrame(
        {"FID": [1], "STRM_VAL": [1.0]},
        geometry=[LineString(line)],
        crs="EPSG:2154",
    )
    write_layer(made.path, "stream_network_observed", shifted)
    return open_run(made.path)


# -- kernel checks ----------------------------------------------------------------------------


def test_binned_arrows_measures_directional_agreement():
    points = np.array([[0.0, 0.0], [1.0, 0.0], [10.0, 10.0], [11.0, 10.0]])
    # First bin agrees (+x, +x -> length 1); second bin disagrees (+x, -x -> length 0).
    unit = np.array([[1.0, 0.0], [1.0, 0.0], [1.0, 0.0], [-1.0, 0.0]])
    arrows, step = _binned_arrows(points, unit, bins=2)
    assert step == pytest.approx(5.5)
    assert arrows.shape == (2, 4)
    lengths = np.hypot(arrows[:, 2], arrows[:, 3])
    np.testing.assert_allclose(sorted(lengths), [0.0, 1.0])


# -- network() --------------------------------------------------------------------------------


def test_network_agreement_matches_criterion_numbers(run: Run):
    fig = network(run, show="agreement", time="2002-07-01", seepage_threshold=0.0)
    assert len(fig.axes) == 1
    ax = fig.axes[0]
    assert ax.get_title(loc="left") == "Network agreement, June 2002"
    right = ax.get_title(loc="right")
    assert "0 m" in right
    labels = [text.get_text() for text in ax.get_legend().get_texts()]
    # Cell 11 is open water and leaves both supports; the other 4 cells of column 3 agree.
    assert labels == ["simulated and mapped (4)", "simulated only (0)", "mapped only (0)"]


def test_network_agreement_on_shifted_map_reports_distances(scratch: Path):
    shifted = _with_shifted_map(scratch)
    crit = network_criterion(
        shifted, state="2002-07-01", seepage_threshold=0.0, visible_flow="0 L/s"
    )
    fig = network(shifted, show="agreement", time="2002-07-01", seepage_threshold=0.0)
    right = fig.axes[0].get_title(loc="right").strip()  # above the left title when both are long
    assert right == (
        f"$D_{{so}}$ {crit['D_so']:.0f} m · $D_{{os}}$ {crit['D_os']:.0f} m · $J$ {crit['J']:.0f} m"
    )


def test_the_two_distances_and_the_two_disagreements_keep_their_side(scratch: Path):
    """The map holds the two southern cells of column 3 only: what is simulated above is in excess."""
    short = _with_shifted_map(scratch, name="short", line=((35.0, 19.0), (35.0, 5.0)))
    fig = network(short, time="2002-07-01", seepage_threshold=0.0)
    labels = [text.get_text() for text in fig.axes[0].get_legend().get_texts()]
    assert labels == ["simulated and mapped (2)", "simulated only (2)", "mapped only (0)"]
    right = fig.axes[0].get_title(loc="right")
    assert "$D_{os}$ 0 m" in right and "$D_{so}$ 0 m" not in right
    ax = network(short, show="distance", time="2002-07-01", seepage_threshold=0.0).axes[0]
    drawn = np.asarray(ax.collections[0].get_array(), dtype=float)
    # 3 and 7 flow south to the open water of the cell 11, which counts as mapped
    np.testing.assert_allclose(drawn[[3, 7]], [20.0, 10.0])


def test_a_bad_word_of_a_network_is_refused(run: Run):
    for wrong in ({"show": "nope"}, {"seepage_threshold": -1.0}):
        with pytest.raises(DisplayError, match="E700"):
            network(run, **wrong)


def test_network_flowing_draws_active_cells(run: Run):
    fig = network(
        run, show="flowing", time="2002-07-01", seepage_threshold=0.0, visible_flow="0 L/s"
    )
    assert len(fig.axes) == 1
    ax = fig.axes[0]
    assert ax.get_title(loc="left") == "Simulated network"
    labels = [text.get_text() for text in ax.get_legend().get_texts()]
    assert labels == [f"flowing ({len(AXIS)})"]


def test_network_frequency_draws_exact_share_and_colour_bar(run: Run):
    fig = network(run, show="frequency", seepage_threshold=0.0, visible_flow="0 L/s")
    assert len(fig.axes) == 2
    ax, cbar_ax = fig.axes
    assert ax.get_title(loc="left") == "Simulated network"
    assert "12 periods" in ax.get_title(loc="right")
    assert cbar_ax.get_ylabel() == "Share of periods flowing"
    # Odd months only -> 6 / 12 = 0.5 on column 3, NaN on dry cells.
    drawn = np.asarray(ax.collections[0].get_array(), dtype=float)
    assert drawn.size == N_CELLS
    np.testing.assert_allclose(drawn[list(AXIS)], 0.5)
    others = np.setdiff1d(np.arange(N_CELLS), AXIS)
    assert np.all(np.isnan(drawn[others]))


def test_network_distance_draws_bar_with_unit_and_refuses_zero_gap(run: Run, scratch: Path):
    with pytest.raises(DisplayError) as exc:
        network(run, show="distance", time="2002-07-01", seepage_threshold=0.0)
    assert exc.value.code == "E700"

    shifted = _with_shifted_map(scratch, name="shifted_dist")
    fig = network(shifted, show="distance", time="2002-07-01", seepage_threshold=0.0)
    assert len(fig.axes) == 2
    ax, cbar_ax = fig.axes
    assert ax.get_title(loc="left") == "Downslope distance, June 2002"
    assert cbar_ax.get_ylabel() == "Downslope distance (m)"


def test_network_drained_draws_dem_lines_and_refuses_when_missing(run: Run):
    with pytest.raises(DisplayError) as exc:
        network(run, show="drained")
    assert exc.value.code == "E700"

    lines = gpd.GeoDataFrame(
        {"FID": [1], "STRM_VAL": [1.0]},
        geometry=[LineString([(15.0, 45.0), (15.0, 5.0)])],
        crs="EPSG:2154",
    )
    write_layer(run.path, "stream_network", lines)
    fig = network(run, show="drained")
    assert len(fig.axes) == 1
    assert fig.axes[0].get_title(loc="left") == "DEM-drained network"
    # 40 m of stream over the 18 active cells of 100 m2
    assert "· 22.22 km km" in fig.axes[0].get_title(loc="right")


# -- observed_network_heads() and flow_directions() -------------------------------------------


def test_observed_network_heads_draws_traced_cells_and_heads(run: Run):
    fig = observed_network_heads(run, heads_radius=20.0, heads_min_area=0.0)
    assert len(fig.axes) == 1
    ax = fig.axes[0]
    assert ax.get_title(loc="left") == "Observed network heads"
    assert "traced" in ax.get_title(loc="right")
    labels = [text.get_text() for text in ax.get_legend().get_texts()]
    assert any(label.startswith("Traced (") for label in labels)
    assert any(label.startswith("Head kept (") for label in labels)


def test_observed_network_heads_refuses_missing_table(scratch: Path):
    made = make_derive_run(scratch, name="no_obs", seasonal=True, release_axis=True)
    (made.path / "tables" / "stream_network_observed.parquet").unlink()
    with pytest.raises(DisplayError) as exc:
        observed_network_heads(open_run(made.path))
    assert exc.value.code == "E700"


def test_flow_directions_draws_quiver_and_elevation_bar(run: Run):
    fig = flow_directions(run, bins=2)
    assert len(fig.axes) == 2
    ax, cbar_ax = fig.axes
    assert ax.get_title(loc="left") == "Flow directions"
    assert cbar_ax.get_ylabel() == "Ground altitude (m)"
    assert "bins" in ax.get_title(loc="right")
    arrows = next(c for c in ax.collections if hasattr(c, "U"))
    assert (np.asarray(arrows.V) < 0).all()  # the ground falls southward


def test_flow_directions_refuses_invalid_bins(run: Run):
    with pytest.raises(DisplayError) as exc:
        flow_directions(run, bins=0)
    assert exc.value.code == "E700"


def test_network_figures_signatures_build_options_models():
    assert set(FIGURES) == {"network", "observed_network_heads", "flow_directions"}
    for name, fn in FIGURES.items():
        first, *rest = inspect.signature(fn, eval_str=True).parameters.values()
        assert first.name == "run"
        fields = {}
        for opt in rest:
            kind, says = opt.annotation, ""
            if get_origin(kind) is Annotated:
                kind, says, *_ = get_args(kind)
            default = ... if opt.default is inspect.Parameter.empty else opt.default
            fields[opt.name] = (kind, Field(default, description=says))
        model = create_model(f"{name}Opts", __base__=Options, **fields)
        model()


@pytest.mark.parametrize("show", ["agreement", "distance", "drained"])
def test_visible_flow_is_refused_where_no_flowing_cell_is_drawn(run: Run, show: str):
    with pytest.raises(DisplayError, match="visible_flow sets the flowing cells"):
        network(run, show=show, visible_flow="1000 L/s")
