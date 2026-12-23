"""`[model.streams.<name>] storage`: the water a channel holds delays and flattens a flood.

The channel is 10 km long and touches no aquifer, so three laws are known. A small rise of the
flow travels at the celerity of the kinematic wave, 5/3 of the speed of the water (Lighthill and
Whitham, 1955). The volume that enters leaves. A flow that never changes stays the same from the
first step, whatever the state the run starts from.
"""

from __future__ import annotations

import numpy as np
import pytest

from hydromodpy.errors import ConfigError
from hydromodpy.pipeline.run import run
from tests.small_project import small

REACHES, LENGTH, WIDTH, SLOPE, MANNING = 20, 500.0, 5.0, 1e-3, 0.035
FLOW = 2.0
STEP, STEPS = 3600.0, 48
FLOOD = np.where((np.arange(STEPS) >= 4) & (np.arange(STEPS) < 8), 1.05 * FLOW, FLOW)
OUTLET = f"main:{REACHES - 1}"


def channel(folder, inflow=FLOOD, *sets):
    """The small catchment with a channel beside it, two days in steps of an hour."""
    reaches = [
        {
            "length": LENGTH,
            "width": WIDTH,
            "slope": SLOPE,
            "top": 100.0 - SLOPE * LENGTH * (i + 0.5),
            "upstream": [i] if i else [],
            "downstream": [i + 2] if i < REACHES - 1 else [],
        }
        for i in range(REACHES)
    ]
    rows = ", ".join(
        "{ " + ", ".join(f"{name} = {value}" for name, value in one.items()) + " }"
        for one in reaches
    )
    flows = f"{{ values = {np.asarray(inflow).tolist()}, unit = 'm3/s' }}"
    return small(
        folder,
        "run.start=2001-01-01",
        "run.end=2001-01-02T23:00:00",
        'run.step="1 hour"',
        'model.recharge={ value = "1 mm/day" }',
        f"model.streams.main={{ manning = {MANNING}, headwater_inflow = {flows}, "
        f"storage = true, reaches = [{rows}] }}",
        *sets,
    )


def outflow(done) -> np.ndarray:
    return done.series("external_outflow", OUTLET).to_numpy()


def centre(flow) -> float:
    """The middle of the flood over the flow of base, s."""
    return float(np.average((np.arange(STEPS) + 1) * STEP, weights=flow - FLOW))


def test_a_flood_travels_at_the_celerity_of_the_wave_and_keeps_its_volume(scratch):
    stored = outflow(run(channel(scratch / "on")))
    at_once = outflow(run(channel(scratch / "off", FLOOD, "model.streams.main.storage=false")))
    depth = (FLOW * MANNING / (WIDTH * SLOPE**0.5)) ** 0.6
    celerity = 5.0 / 3.0 * FLOW / (WIDTH * depth)
    np.testing.assert_allclose(at_once, FLOOD, rtol=1e-6)
    assert centre(stored) - centre(FLOOD) == pytest.approx(REACHES * LENGTH / celerity, rel=0.02)
    assert (stored - FLOW).sum() == pytest.approx((FLOOD - FLOW).sum(), rel=1e-3)
    assert stored.max() < at_once.max()


@pytest.mark.parametrize(
    "start",
    [
        ['run.first_period="steady"'],
        ['run.first_period="transient"', 'model.initial="top"'],
        ['run.first_period="transient"', 'model.initial="steady"'],
        ['run.first_period="transient"', 'model.initial="cycles"'],
    ],
    ids=["steady_period", "a_head", "steady_start", "cycles"],
)
def test_a_constant_flow_is_constant_from_the_first_step(scratch, start):
    """MODFLOW 6 alone starts from an empty channel, the outflow then falls for an hour."""
    even = np.full(STEPS, FLOW)
    np.testing.assert_allclose(outflow(run(channel(scratch, even, *start))), even, rtol=1e-6)


def test_a_run_in_windows_hands_the_water_of_the_channel_over(scratch):
    """The cut at 06:00 falls in the flood, while its water is still in the channel.

    MODFLOW 6 keeps two flows per reach, in and out, and takes one stage to start from. So the
    cut moves the outflow a little: here by less than 3 % of the rise of the flood.
    """
    exact = 'run.precision="exact"'
    whole = outflow(run(channel(scratch / "whole", FLOOD, exact)))
    last = run(channel(scratch / "cut", FLOOD, exact, 'run.chunk="6 hours"'))
    cut = np.concatenate([outflow(one) for one in last.chain()])
    np.testing.assert_allclose(cut[:6], whole[:6], rtol=1e-9)
    np.testing.assert_allclose(cut, whole, atol=0.03 * (FLOOD.max() - FLOW))
    assert (whole[6:] - FLOW).max() > 0.5 * (FLOOD.max() - FLOW)  # the flood was still to come


def test_a_prior_run_without_this_network_is_refused(scratch):
    run(small(scratch))
    child = ['run.name="child"', 'model.initial={ run = "small" }']
    with pytest.raises(ConfigError, match="storage needs the stage of its 20 reaches"):
        run(channel(scratch, FLOOD, *child, 'run.first_period="transient"'))
    # a steady first period sets the stages itself
    run(channel(scratch, FLOOD, *child))
