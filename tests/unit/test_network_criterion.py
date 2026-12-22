"""The network criterion read from a run (`runs/network.py`), on a hand-made sealed run.

The run of `test_derive.make_derive_run` with `release_axis=True` and `seasonal=True`
releases in the 6 odd months of 2002 along column 3 (cells 3, 7, 11, 15, 19), which is also
where the mapped reference line lies, and cell 11 is open water, so it leaves both supports. With the release seeded on the mapped cells and a zero threshold ratio, the
simulated network is the mapped one and the criterion reads a zero gap. With the line moved
to column 2, the gap is positive and equals `|D_so - D_os|` of the components. With a
seasonal release (odd months only), a cell flows in 6 of the 12 periods, so its flow
frequency is 0.5.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
import xarray as xr

from hydromodpy.errors import NotFoundError
from hydromodpy.runs.network import (
    flow_frequency,
    ground_of_run,
    network_criterion,
    observed_cells,
    prepare_network,
    score_network,
    score_release,
)
from hydromodpy.runs.network_options import NetworkOptions
from hydromodpy.runs.run import Run
from hydromodpy.terrain.streams import table_name
from tests.unit.test_derive import AXIS, N_CELLS, make_derive_run


@pytest.fixture
def run(scratch: Path) -> Run:
    # the release runs in the 6 odd months of 2002, on the mapped column 3 only
    return make_derive_run(scratch, seasonal=True, release_axis=True)


def test_the_mapped_line_draws_column_3(run: Run):
    grid = run.grid()
    frame = run.table(table_name("reference"))
    mask = observed_cells(grid, list(frame.geometry), geometry_crs=grid.crs)
    assert set(np.flatnonzero(mask)) == set(AXIS)


def test_identical_networks_give_a_zero_gap(run: Run):
    criterion = network_criterion(run, seepage_threshold=0.0, visible_flow="0 L/s")
    assert criterion["mode"] == "extent"
    assert criterion["years"] == (2002,)
    assert criterion["distance_gap"] == 0.0
    assert criterion["distance_mean"] == 0.0
    assert criterion["D_so"] == 0.0
    assert criterion["D_os"] == 0.0
    # cell 11 is open water: it leaves both supports, the other four cells of column 3 agree
    assert criterion["n_valid"] == 4.0
    assert criterion["n_excess"] == 0.0
    assert criterion["n_missing"] == 0.0


def test_a_shifted_map_gives_the_gap_of_its_components(run: Run):
    import geopandas as gpd
    from shapely.geometry import LineString

    grid = run.grid()
    shifted = gpd.GeoDataFrame(
        {"FID": [1]}, geometry=[LineString([(25.0, 45.0), (25.0, 5.0)])], crs=grid.crs
    )
    criterion = network_criterion(run, shifted, seepage_threshold=0.0, visible_flow="0 L/s")
    assert criterion["distance_gap"] == pytest.approx(abs(criterion["D_so"] - criterion["D_os"]))
    assert criterion["distance_gap"] > 0.0
    assert criterion["distance_mean"] == pytest.approx(
        0.5 * (criterion["D_so"] + criterion["D_os"])
    )
    assert criterion["n_missing"] > 0.0


def test_an_observed_cell_mask_is_accepted(run: Run):
    mask = np.zeros(N_CELLS, dtype=bool)
    mask[list(AXIS)] = True
    criterion = network_criterion(run, mask, seepage_threshold=0.0, visible_flow="0 L/s")
    assert criterion["distance_gap"] == 0.0


def test_flow_frequency_counts_the_flowing_periods(run: Run):
    criterion = network_criterion(run, seepage_threshold=0.0, visible_flow="0 L/s")
    frequency = criterion["flow_frequency"]
    assert frequency.dims == ("face",)
    # the release runs in the 6 odd months of 2002, on column 3 only
    np.testing.assert_allclose(frequency.values[list(AXIS)], 0.5)
    others = np.setdiff1d(np.arange(N_CELLS), AXIS)
    np.testing.assert_allclose(frequency.values[others], 0.0)


def test_flow_frequency_on_arrays(run: Run):
    from hydromodpy.terrain.network import build_network_geometry

    data = run.dataset()
    grid = run.grid()
    geometry = build_network_geometry(
        topography=np.asarray(run.field("ground_altitude").values, dtype="float64"),
        face_node_connectivity=grid.cells,
        cell_centroids=grid.centres,
        cell_area_m2=np.full(N_CELLS, 100.0),
        mean_recharge_m_s=1.0e-9,
        tau_specific_ratio=0.0,
        observed=np.isin(np.arange(N_CELLS), AXIS),
        inactive_mask=np.isin(np.arange(N_CELLS), (5, 6)),
    )
    release = run.field("groundwater_release").values
    frequency = flow_frequency(
        release,
        threshold_m3_s=geometry.threshold_m3_s,
        metric=geometry.metric,
        visible_discharge_m3_s=0.0,
    )
    np.testing.assert_allclose(frequency[list(AXIS)], 0.5)


def test_the_same_numbers_come_from_the_three_functions(run: Run):
    """`ground_of_run` + `prepare_network` + `score_release` give the dict of `network_criterion`."""
    options = NetworkOptions(seepage_threshold=0.0, visible_flow="0 L/s")
    prepared = prepare_network(ground_of_run(run), run.table(table_name("reference")), options)
    data = run.dataset()
    release = np.asarray(run.field("groundwater_release").values, dtype="float64")
    bounds = np.asarray(data["time_bounds"].values)
    score = score_release(prepared, release, bounds)
    criterion = network_criterion(run, seepage_threshold=0.0, visible_flow="0 L/s")
    assert score.signed == criterion["J_signed"]
    assert score.gap == criterion["distance_gap"]
    assert score.mean == criterion["distance_mean"]
    assert score.years == tuple(criterion["years"])
    for key, value in score.components.items():
        assert value == criterion[key]
    np.testing.assert_allclose(score.frequency, criterion["flow_frequency"].values)
    assert (
        score_network(run, seepage_threshold=0.0, visible_flow="0 L/s") == criterion["distance_gap"]
    )
    assert (
        score_network(run, metric="distance_mean", seepage_threshold=0.0, visible_flow="0 L/s")
        == criterion["distance_mean"]
    )


def test_a_date_state_reads_the_period_that_holds_it(run: Run):
    """`state = "2002-07-01"` scores the July state, whose release is positive on the axis."""
    criterion = network_criterion(
        run, state="2002-07-01", seepage_threshold=0.0, visible_flow="0 L/s"
    )
    assert criterion["mode"] == "one_state"
    assert criterion["years"] == ()
    assert criterion["distance_gap"] == 0.0


def test_the_minimal_state_needs_the_whole_year(run: Run):
    """The seasonal release flows 6 of 12 months, so the minimal mask is empty: signed = -L_cap."""
    criterion = network_criterion(run, state="minimal", seepage_threshold=0.0, visible_flow="0 L/s")
    assert criterion["mode"] == "extent"
    assert criterion["J_signed"] == -criterion["L_cap"]
    assert np.isnan(criterion["D_so"])
    assert any("empty" in word for word in criterion["verdict"])
