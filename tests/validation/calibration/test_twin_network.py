"""The stream-network twin: K over R by bisection on `distance_gap`, and a wrong map fails it.

A plane written in a TOML drains on its top: a 1000 x 20 m strip of 2 m cells sloping 30 m
to the left, 30 m thick, recharged at 0.864 mm/day, in steady state. The truth run at
K_TRUE seeps where the release exceeds the seepage threshold of the criterion, and those
cells drawn down the descent are the mapped streams. The calibration looks for K alone by
bisection on the signed gap between the simulated and the mapped network, and must land
within 1 % of K_TRUE: at 2 m cells the zero plateau of the gap is one cell over the length
of the unsaturated slope, about 0.6 % of K.

The twin has to fail too: a map drawn at another conductivity must give that other
conductivity, not the true one. That is the statement of the wrong-map test; asserting a
set of failed checks read off a report is not, because the report is not the thing that
carries the answer.
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from hydromodpy.config.load import load  # noqa: E402
from tests.small_project import TEXT, small, small_file  # noqa: E402

K_TRUE_M_S = 6.0e-6
"""The conductivity of the truth run the map is drawn from."""

K_OTHER_M_S = 7.0e-6
"""The other conductivity a wrong map is drawn at."""

K_RECOVERY_REL = 0.01
"""The recovery band: the plateau of the criterion at 2 m cells is 0.6 % of K."""

RECHARGE_MM_DAY = "0.864 mm/day"
"""The recharge of the hillslope, the R the streams tell K over."""

SEEPAGE_SHARE = 0.02
"""The share of the mean recharge a releasing cell must exceed to seed a stream."""

CELL_AREA_M2 = 4.0
"""The area of one 2 m cell of the strip, m2."""

PLANE = (
    TEXT.replace('step = "1 month"\nfirst_period = "steady"', 'regime = "steady"')
    .replace(
        "values = [1.0, 0.4, 0.9, 1.6, 0.2, 0.0, 0.1, 0.0, 0.5, 1.2, 1.4, 0.7]", "value = 0.864"
    )
    .replace("size = [1000, 1000]", "size = [1000, 20]")
    .replace("cells = [10, 10]", "cells = [500, 10]")
    .replace("right_to_left_amplitude = 5", "right_to_left_amplitude = 30")
)
"""The steady plane of the twin, as a TOML text."""

CALIBRATION = """
[data.hydrography]
sources = [{ source = "file", path = "streams.gpkg" }]
[calibration]
name = "network"
parallel = 2
[calibration.parameters.K]
bounds = ["7e-7 m/s", "3e-5 m/s"]
scale = "log"
[calibration.targets.streams]
observed = "data.hydrography"
metric = "distance_gap"
[[calibration.phases]]
name = "conductivity"
parameters = ["K"]
targets = ["streams"]
regime = "steady"
set = { "model.recharge" = "0.864 mm/day" }
method = "bisection"
max_trials = 20
"""
"""The calibration of the twin: one parameter, one network target, a bisection."""


def _mapped_streams(root: Path, k_m_s: float) -> None:
    """Run the truth at `k_m_s` and draw the mapped streams from its release."""
    import geopandas as gpd
    from shapely.geometry import LineString

    from hydromodpy.pipeline.run import run

    flat = run(
        small(
            root,
            'run.name="truth"',
            f'model.K="{k_m_s} m/s"',
            f'model.recharge="{RECHARGE_MM_DAY}"',
        )
    )
    dataset, centres = flat.dataset(), flat.grid().centres
    release = flat.field("groundwater_release").values[-1]
    mean_recharge = float(dataset.attrs["mean_recharge_m_s"])
    wet = np.flatnonzero(release > SEEPAGE_SHARE * mean_recharge * CELL_AREA_M2)
    receiver = dataset["descent_receiver"].values.astype(int)
    lines = [LineString([centres[c], centres[receiver[c]]]) for c in wet if receiver[c] >= 0]
    gpd.GeoDataFrame(geometry=lines, crs="EPSG:2154").to_file(root / "streams.gpkg")


def _project(root: Path, k_map_m_s: float) -> None:
    """Write the plane, its map drawn at `k_map_m_s`, and the calibration."""
    small_file(root, PLANE)
    _mapped_streams(root, k_map_m_s)
    file = root / "project.toml"
    file.write_text(file.read_text() + CALIBRATION)


def _calibrated(root: Path):
    """Play the calibration of the project in `root` and give its session."""
    from hydromodpy.pipeline.calibrate import calibrate

    return calibrate(load(root / "project.toml"), parallel=2)


@pytest.mark.validation
@pytest.mark.slow
def test_the_network_twin_finds_the_conductivity_of_its_map(scratch) -> None:
    """Bisection on `distance_gap` lands within 1 % of the K the map was drawn at."""
    _project(scratch, K_TRUE_M_S)
    session = _calibrated(scratch)
    found = session.values["K"]
    error = abs(found / K_TRUE_M_S - 1.0)
    trials = session.trials()
    print(
        f"network twin: K = {found:.6g} m/s, truth {K_TRUE_M_S:g}, error {error:.3%}, "
        f"{len(trials)} trials, best cost {trials['cost'].min():.3g}"
    )
    assert session.status == "completed"
    assert error <= K_RECOVERY_REL, f"K = {found:g}, {error:.3%} off the truth"


@pytest.mark.validation
@pytest.mark.slow
def test_a_map_drawn_at_another_conductivity_does_not_give_the_true_one(scratch) -> None:
    """A wrong map must not give the true K: the search follows the map it is given."""
    _project(scratch, K_OTHER_M_S)
    session = _calibrated(scratch)
    found = session.values["K"]
    off_true = abs(found / K_TRUE_M_S - 1.0)
    off_map = abs(found / K_OTHER_M_S - 1.0)
    print(
        f"wrong map: K = {found:.6g} m/s, {off_true:.3%} off the true K, {off_map:.3%} off the map K"
    )
    assert off_true > K_RECOVERY_REL, (
        f"a map drawn at {K_OTHER_M_S:g} m/s gave the true K ({found:g}): the twin has no power"
    )
    assert off_map <= 0.05, f"K = {found:g} is {off_map:.3%} off the conductivity of its map"
