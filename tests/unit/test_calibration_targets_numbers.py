"""The numbers of `[calibration.targets.<name>.scoring]` reach the cost of a trial."""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest

from hydromodpy.calibration.targets import (
    SeriesTarget,
    _cost_of_pairs,
    _log_likelihood,
    _warn_of_another_water,
)
from hydromodpy.runs.score import Pairs
from hydromodpy.scoring import nse_log

SIMULATED = np.array([0.0, 1.0, 3.0, 2.0, 5.0])
OBSERVED = np.array([0.5, 1.5, 2.0, 2.0, 4.0])


@pytest.mark.parametrize("share", [0.01, 0.5])
def test_the_floor_of_the_logarithms_is_a_key(share):
    target = SeriesTarget(
        metric="nse_log", observed="data.discharge", scoring={"log_floor_share": share}
    )
    pair = Pairs(SIMULATED, OBSERVED)
    cost = _cost_of_pairs("nse_log", [pair], target.scoring)
    assert cost == pytest.approx(1 - nse_log(SIMULATED, OBSERVED, eps=share * 2.0))
    eps = share * 2.0
    missed = np.log(SIMULATED + eps) - np.log(OBSERVED + eps)
    expected = -0.5 * np.sum((missed / (0.1 / (2.0 + eps))) ** 2)
    assert _log_likelihood("nse_log", pair, 0.1, target.scoring) == pytest.approx(expected)


@pytest.mark.parametrize(("synthetic", "said"), [(False, 1), (True, 0)])
def test_a_discharge_without_a_catchment_is_said(synthetic, said, recwarn):
    model = SimpleNamespace(catchment_runoff=np.zeros(1), descent=None)
    scene = SimpleNamespace(model=model, site=SimpleNamespace(synthetic=synthetic))
    _warn_of_another_water("q", scene)
    assert len([w for w in recwarn if "the site has no catchment" in str(w.message)]) == said
