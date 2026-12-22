"""First-order decay in a closed box at rest, against the closed form of the implicit step.

Compared with: c(t) = c0 exp(-lambda t) of a closed cell at rest. With no flow, no recharge
and no dispersion, MODFLOW 6 GWT integrates the MST first-order decay with backward Euler,
so the exact discrete law of the run is c_n = c0 (1 + lambda dt)^-n, which differs from the
continuum law by lambda dt / 2 at first order in dt. Both laws are checked on one run through
the library: a one-cell `Model` with no boundary, the flow solved, the GWT transport beside
it, and the concentration read into a `MemoryStore` at every step.

The decay rate is in 1/s (the GWT clock is seconds): lambda = 1e-6 1/s over 1e6 s with 200
steps, so lambda dt = 5e-3. The discrete law must hold to the closure of the transport solver
(1e-8 of the concentration scale), the continuum law to lambda dt.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
from flow_helpers import assert_metric_below, box_grid, one_layer_model, require_binaries
from transport_helpers import (
    MF6_RUNTIME,
    SECONDS_PER_DAY,
    read_results,
    run_flow,
    time_axis,
)

from hydromodpy.call import Call
from hydromodpy.model.initial import HeadRule
from hydromodpy.solvers import mf6_gwt, solve

DECAY_RATE_PER_S = 1.0e-6
TOTAL_SECONDS = 1.0e6
STEPS = 200
START_CONCENTRATION = 1.0
POROSITY = 0.25

DISCRETE_LAW_MAX_REL_ERROR = 1.0e-8  # the closure of the transport solver is 1e-8 of the scale
CONTINUUM_LAW_FACTOR = 1.0  # the continuum law holds to lambda dt (first order in dt)


@pytest.mark.validation
@pytest.mark.analytical
@pytest.mark.transient
@pytest.mark.mf6
@pytest.mark.slow
def test_first_order_decay_follows_the_implicit_step_law(scratch: Path):
    """One closed cell at rest: c_n against (1 + lambda dt)^-n and against exp(-lambda t)."""
    require_binaries("mf6")
    grid = box_grid("regular", 1.0, 1.0, 1.0)
    model = one_layer_model(
        grid,
        ground=1.0,
        bottom=0.0,
        K=1e-4,
        Sy=0.1,
        Ss=1e-5,
        recharge=np.zeros((1, 1)),
        time=time_axis(1, TOTAL_SECONDS, STEPS, steady=False),
        initial=HeadRule("custom", 1.0),
        boundaries=(),
    )
    folder = scratch / "decay"
    folder.mkdir(parents=True, exist_ok=True)
    call = Call.local(folder)
    flow = run_flow(model, call)
    sim = solve(
        model,
        "modflow6_gwt",
        mf6_gwt.Options(
            initial_concentration=START_CONCENTRATION,
            recharge_concentration=0.0,
            porosity=POROSITY,
            react_order=1,
            decay_rate=f"{DECAY_RATE_PER_S} 1/s",
        ),
        call,
        upstream=(flow,),
        label="NO3",
    )
    store = read_results(flow, sim)
    conc = store.fields["concentration_no3"][:, 0, 0]
    times = np.asarray(flow.native["times"], dtype=float)
    dt = TOTAL_SECONDS / STEPS
    steps = np.arange(1, STEPS + 1)
    discrete = START_CONCENTRATION * (1.0 + DECAY_RATE_PER_S * dt) ** (-steps)
    continuum = START_CONCENTRATION * np.exp(-DECAY_RATE_PER_S * times)
    discrete_error = float(np.max(np.abs(conc - discrete) / discrete))
    continuum_error = float(np.max(np.abs(conc - continuum) / continuum))
    assert_metric_below(
        "Largest relative error against the discrete law c0 (1 + lambda dt)^-n",
        discrete_error,
        DISCRETE_LAW_MAX_REL_ERROR,
    )
    assert_metric_below(
        "Largest relative error against the continuum law c0 exp(-lambda t), in units of lambda dt",
        continuum_error / (DECAY_RATE_PER_S * dt),
        CONTINUUM_LAW_FACTOR,
    )
