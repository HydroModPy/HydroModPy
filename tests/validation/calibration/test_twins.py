"""Twin validation: every calibration finds the truth it was built with.

One row of `twins.CASES` per physical situation of the twin set: Dupuit between fixed heads
(noise free, on a perturbed mesh, with noise on the flux, as a posterior), K by zones on the
same strip, a linearised recharge step (noise free, and with noise on the flux alone), a
nonlinear reservoir, 1D groundwater, a Brutsaert recession. Each test builds the truth,
plays `hydromodpy.calibration.search` on the cost (`twins.calibrate`), and checks the values
found against the truth within the tolerance of the case, never loosened. The noisy width
is checked over seeds on the Brutsaert case, the cheapest closed form: the posterior sample
of each seed must hold the truth, and the share of the seeds that do is printed. A plane
written in a TOML goes through `hydromodpy.pipeline.calibrate.calibrate`, and a search
started at the truth must stay there to round-off, which is the closure row of the
tolerances.
"""

from __future__ import annotations

import math
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from twins import CASES, build_brutsaert, calibrate, check, errors_of  # noqa: E402

from hydromodpy.calibration import Parameter, search  # noqa: E402

NOISE_FREE = (
    "dupuit",
    "dupuit_perturbed",
    "piecewise_k",
    "recharge_step",
    "reservoir",
    "groundwater_1d",
    "brutsaert",
)
"""The cases whose observations carry no noise."""

NOISY = ("dupuit_noisy", "recharge_step_noisy_flux")
"""The cases whose observations carry noise, found within the width of the case."""

WIDTH_SEEDS = 16
"""Seeds of the coverage run of the noisy width."""


@pytest.mark.validation
@pytest.mark.fast
@pytest.mark.parametrize("name", NOISE_FREE)
def test_a_noise_free_twin_finds_the_truth(name: str, scratch) -> None:
    """The values found are within the tolerance of the case on every parameter."""
    twin = CASES[name]
    built = twin.build(scratch / name)
    result = calibrate(twin, scratch / name)
    errors = check(result, built, twin)
    print(f"{name}: " + ", ".join(f"{k}={v:.3g}" for k, v in errors.items()))


@pytest.mark.validation
@pytest.mark.fast
@pytest.mark.parametrize("name", NOISY)
def test_a_noisy_twin_finds_the_truth_within_its_width(name: str, scratch) -> None:
    """With noise on the observations, the answer stays within the width the case allows."""
    twin = CASES[name]
    built = twin.build(scratch / name)
    result = calibrate(twin, scratch / name)
    errors = check(result, built, twin)
    print(f"{name}: " + ", ".join(f"{k}={v:.3g}" for k, v in errors.items()))


@pytest.mark.validation
@pytest.mark.fast
def test_the_posterior_holds_the_truth(scratch) -> None:
    """The chain of the posterior case gives a sample, and the sample holds the truth."""
    twin = CASES["dupuit_posterior"]
    built = twin.build(scratch / "posterior")
    result = calibrate(twin, scratch / "posterior")
    errors = check(result, built, twin)
    sample = result.sample()["K"]
    inside = sample[(sample >= 1e-4 - 2e-5) & (sample <= 1e-4 + 2e-5)]
    assert inside.size >= 1, (
        f"no state of the chain is within the tolerance of the truth: {sample.min():.6g} "
        f"to {sample.max():.6g}, truth 1e-4"
    )
    print(
        f"dupuit_posterior: best error {errors['K']:.3g}, sample {sample.min():.6g} to "
        f"{sample.max():.6g}, {inside.size} of {sample.size} states within the tolerance"
    )


@pytest.mark.validation
@pytest.mark.fast
def test_the_width_covers_the_truth_over_seeds(scratch) -> None:
    """Over seeds of the noisy Brutsaert case, the announced width holds the gap to the truth.

    The width is what the chain announces, 1.96 times the standard deviation of its sample.
    On each seed the error of the answer on every parameter must stay inside that width;
    the share of the seeds that do is printed.
    """
    twin = CASES["brutsaert"]
    covered = 0
    for seed in range(WIDTH_SEEDS):
        built = build_brutsaert(scratch / f"seed-{seed}", noise_seed=11 + seed)
        result = search(
            built.cost,
            twin.parameters,
            method="da_mh_gp",
            max_trials=140,
            seed=seed,
            chain_length=100,
            burn_in=20,
            n_init=8,
            retrain_every=4,
            noise=0.25,  # the RMSE of the noisy discharge, m3/s, the accuracy the chain reads
        )
        sample = result.sample()
        covered += int(
            all(
                abs(result.values[name] - truth) <= 1.96 * float(sample[name].std())
                for name, truth in twin.truth.items()
            )
        )
    share = covered / WIDTH_SEEDS
    print(
        f"the announced width holds the gap to the truth on {covered} of {WIDTH_SEEDS} seeds ({share:.0%})"
    )
    assert share >= 0.75


@pytest.mark.validation
@pytest.mark.slow
def test_a_plane_written_in_a_toml_calibrates_on_its_head(scratch) -> None:
    """The same twin through a project: a plane in a TOML, `calibrate` plays the search."""
    from hydromodpy.config.load import load
    from hydromodpy.pipeline.calibrate import calibrate as calibrate_project
    from hydromodpy.pipeline.run import run
    from tests.small_project import TEXT, small

    k_true = 3e-5
    text = (
        TEXT.replace('step = "1 month"\nfirst_period = "steady"', 'regime = "steady"')
        .replace(
            "values = [1.0, 0.4, 0.9, 1.6, 0.2, 0.0, 0.1, 0.0, 0.5, 1.2, 1.4, 0.7]", "value = 0.8"
        )
        .replace("right_to_left_amplitude = 5", "right_to_left_amplitude = 20")
    )
    (scratch / "project.toml").write_text(text)
    truth = run(small(scratch, 'run.name="truth"', f'model.K="{k_true} m/s"'))
    head = float(truth.field("head").values[-1, 0, 5 * 10 + 8])
    (scratch / "project.toml").write_text(
        text
        + f"""
[calibration]
name = "plane"
method = {{ name = "scipy_nelder_mead", xatol = 0.005 }}
[calibration.parameters.K]
bounds = ["1e-6 m/s", "1e-4 m/s"]
scale = "log"
[calibration.targets.head]
observed = [{head!r}]
variable = "head"
cell = [0, 5, 8]
metric = "rmse"
accuracy = "0.01 m"
"""
    )
    session = calibrate_project(load(scratch / "project.toml"))
    found = session.values["K"]
    error = abs(found / k_true - 1.0)
    print(f"plane toml: K = {found:.6g}, truth {k_true:g}, relative error {error:.3g}")
    assert error <= 0.05


@pytest.mark.validation
@pytest.mark.fast
def test_a_search_started_at_the_truth_stays_there(scratch) -> None:
    """Closure: bounds symmetric about the truth in log, the first trial is the truth.

    The cost at the truth is the round-off of the solver, so after three evaluations of the
    simplex the best cost and the error on K are at machine precision.
    """
    from twins import build_dupuit

    twin = CASES["dupuit"]
    built = build_dupuit(scratch / "closure")
    low = 1e-4 / math.sqrt(2.0)
    high = 1e-4 * math.sqrt(2.0)
    parameters = {"K": Parameter(low, high, scale="log", start=1e-4)}
    result = search(
        built.cost,
        parameters,
        method="scipy_nelder_mead",
        max_trials=3,
        seed=0,
        xatol=1e-12,
        fatol=1e-12,
    )
    assert result.best.cost <= 1e-12, f"cost at the truth is {result.best.cost:g}"
    assert abs(result.values["K"] / 1e-4 - 1.0) <= 1e-12, f"K = {result.values['K']:g}"
    print(f"closure: cost {result.best.cost:g}, K = {result.values['K']:.17g}")
