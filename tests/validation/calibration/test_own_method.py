"""What a script can add without touching the library: a method, a metric, a target kind.

As a user would in a script. A golden-section search and a random walk Metropolis are each
written as one generator, passed as `Method(...)` to `search` on a small twin, and find the
truth. A metric written as `"module:function"` in a TOML is read from the module on disk
and plays a calibration of a plane. A new kind of target cannot be added from a bare script,
because `KINDS` is frozen at import; it needs an installed entry point of the
`hydromodpy.calibration.evaluator` group, which the last test proves in a fresh interpreter.
"""

from __future__ import annotations

import math
import os
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

from hydromodpy.calibration import Answer, BudgetSpent, Method, Parameter, search
from hydromodpy.options import Options

REPO = Path(__file__).resolve().parents[3]
"""The root of the tree, for the PYTHONPATH of the probe interpreters."""

STRIP_L_M, STRIP_LY_M = 400.0, 50.0
"""The Dupuit strip of the closed-form twin, m."""

WEST_HEAD_M, EAST_HEAD_M = 10.0, 5.0
"""The heads held on the two faces of the strip, m."""

K_TRUE_M_S = 3.0e-5
"""The conductivity of the closed-form twin, m/s."""


def _dupuit_discharge(k_m_s: float) -> float:
    """The steady discharge of the Dupuit strip between the fixed heads, m3/s.

    q = K ly (h_w^2 - h_e^2) / (2 L), the Dupuit-Forchheimer formula of the strip.
    """
    return k_m_s * STRIP_LY_M * (WEST_HEAD_M**2 - EAST_HEAD_M**2) / (2.0 * STRIP_L_M)


class GoldenOptions(Options):
    """[options of the golden section] the bracket, on the scale of the search, at which it stops."""

    width: float = 1e-3


def golden_section(space, options, rng, budget):
    """The golden-section search of the minimum of a unimodal cost, one point at a time."""
    low, high = float(space.low[0]), float(space.high[0])
    shrink = (math.sqrt(5.0) - 1.0) / 2.0
    left = high - shrink * (high - low)
    right = low + shrink * (high - low)
    (trial_left,) = yield [[left]]
    (trial_right,) = yield [[right]]
    while high - low > options.width:
        if trial_left.cost < trial_right.cost:
            high, right, trial_right = right, left, trial_left
            left = high - shrink * (high - low)
            (trial_left,) = yield [[left]]
        else:
            low, left, trial_left = left, right, trial_right
            right = low + shrink * (high - low)
            (trial_right,) = yield [[right]]
    return Answer(bracket=(low, high))


class WalkOptions(Options):
    """[options of the random walk Metropolis] the step, a share of the width of the space."""

    step: float = 0.15
    burn_in: int = 20


def random_walk_metropolis(space, options, rng, budget):
    """A random walk Metropolis: propose a point, accept on the cost ratio, keep the chain."""
    point = space.start()
    (trial,) = yield [point]
    kept = [trial]
    try:
        while True:
            proposal = space.clip(
                point + options.step * space.width * rng.standard_normal(space.size)
            )
            (trial,) = yield [proposal]
            if trial.cost <= kept[-1].cost or rng.random() < math.exp(kept[-1].cost - trial.cost):
                point = proposal
                kept.append(trial)
    except BudgetSpent:
        return Answer(sample=np.array([kept_trial.point for kept_trial in kept[options.burn_in :]]))


@pytest.mark.validation
@pytest.mark.fast
def test_a_golden_section_written_in_a_script_finds_the_conductivity() -> None:
    """The golden section, passed as `Method(...)`, brackets the truth of the Dupuit twin."""
    observed = _dupuit_discharge(K_TRUE_M_S)

    def cost(values) -> float:
        return (_dupuit_discharge(values["K"]) / observed - 1.0) ** 2

    result = search(
        cost,
        {"K": Parameter(1e-6, 1e-3, scale="log")},
        method=Method(golden_section, Options=GoldenOptions),
        max_trials=60,
        seed=3,
    )
    error = abs(result.values["K"] / K_TRUE_M_S - 1.0)
    width = result.answer.bracket[1] - result.answer.bracket[0]
    print(
        f"golden section: K = {result.values['K']:.6g}, error {error:.3%}, "
        f"bracket width {width:.2g}, {len(result.trials)} trials, {result.status}"
    )
    assert result.settled
    assert width <= GoldenOptions().width
    assert error <= 0.01


@pytest.mark.validation
@pytest.mark.fast
def test_a_random_walk_metropolis_gives_a_sample() -> None:
    """The Metropolis chain, passed as `Method(...)`, finds the middle of the bowl and samples."""
    truth = {"x": 0.3, "y": 0.7}

    def cost(values) -> float:
        return (values["x"] - truth["x"]) ** 2 + (values["y"] - truth["y"]) ** 2

    result = search(
        cost,
        {"x": Parameter(0.0, 1.0), "y": Parameter(0.0, 1.0)},
        method=Method(random_walk_metropolis, Options=WalkOptions),
        max_trials=300,
        seed=5,
    )
    sample = result.sample()
    errors = {name: abs(result.values[name] - value) for name, value in truth.items()}
    print(f"metropolis: best {result.values}, errors {errors}, sample {sample['x'].size} states")
    assert max(errors.values()) <= 0.05
    assert sample["x"].size >= 100
    assert float(sample["x"].std()) > 0.01  # a chain that moves, not the best point repeated


@pytest.mark.validation
@pytest.mark.slow
def test_a_metric_named_module_function_in_a_toml(scratch) -> None:
    """A metric of the user's, `metric = "module:function"`, plays a calibration of a plane."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from hydromodpy.config.load import load
    from hydromodpy.pipeline.calibrate import calibrate
    from hydromodpy.pipeline.run import run
    from tests.small_project import TEXT, small

    (scratch / "mymetrics.py").write_text(
        "import numpy as np\n\n\ndef relative_rmse(simulated, observed):\n"
        '    """The RMSE of the relative errors, the metric of this test."""\n'
        "    return float(np.sqrt(np.mean(((simulated - observed) / observed) ** 2)))\n"
    )
    sys.path.insert(0, str(scratch))
    k_true = 3e-5
    text = (
        TEXT.replace('step = "1 month"\nfirst_period = "steady"', 'regime = "steady"')
        .replace(
            "values = [1.0, 0.4, 0.9, 1.6, 0.2, 0.0, 0.1, 0.0, 0.5, 1.2, 1.4, 0.7]", "value = 0.8"
        )
        .replace("right_to_left_amplitude = 5", "right_to_left_amplitude = 20")
    )
    (scratch / "project.toml").write_text(text)
    head = float(
        run(small(scratch, 'run.name="truth"', f'model.K="{k_true} m/s"'))
        .field("head")
        .values[-1, 0, 5 * 10 + 8]
    )
    (scratch / "project.toml").write_text(
        text
        + f"""
[calibration]
name = "own_metric"
method = {{ name = "scipy_nelder_mead", xatol = 0.005 }}
[calibration.parameters.K]
bounds = ["1e-6 m/s", "1e-4 m/s"]
scale = "log"
[calibration.targets.head]
observed = [{head!r}]
variable = "head"
cell = [0, 5, 8]
metric = "mymetrics:relative_rmse"
accuracy = "0.01 m"
"""
    )
    session = calibrate(load(scratch / "project.toml"))
    error = abs(session.values["K"] / k_true - 1.0)
    print(f"own metric: K = {session.values['K']:.6g}, error {error:.3%}, status {session.status}")
    assert session.status == "completed"
    assert error <= 0.05


@pytest.mark.validation
@pytest.mark.fast
def test_a_new_kind_of_target_needs_an_installed_plugin(scratch) -> None:
    """`KINDS` is frozen at import; an installed entry point of its group adds a kind.

    Two fresh interpreters say it: without a plugin the registry holds the three built-in
    kinds and refuses an assignment, with one it holds the kind of the plugin.
    """
    probe = (
        "from hydromodpy.calibration.targets import KINDS;print(sorted(KINDS));KINDS['x'] = None"
    )
    env = {**os.environ, "OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1"}
    plain = subprocess.run(
        [sys.executable, "-c", probe],
        env={**env, "PYTHONPATH": str(REPO)},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert plain.returncode != 0 and "['balance', 'network', 'series']" in plain.stdout, (
        plain.stdout
    )
    assert "does not support item assignment" in plain.stderr

    dist_info = scratch / "myplug-0.1.dist-info"
    dist_info.mkdir()
    (dist_info / "METADATA").write_text("Metadata-Version: 2.1\nName: myplug\nVersion: 0.1\n")
    (dist_info / "entry_points.txt").write_text(
        "[hydromodpy.calibration.evaluator]\nmine = myplug:MY_KIND\n"
    )
    (scratch / "myplug.py").write_text(
        "from hydromodpy.calibration.targets import Kind, SeriesTarget\n"
        "MY_KIND = Kind(SeriesTarget, None, None, lambda metric: False)\n"
    )
    plugged = subprocess.run(
        [sys.executable, "-c", probe],
        env={**env, "PYTHONPATH": f"{scratch}{os.pathsep}{REPO}"},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert plugged.returncode != 0, plugged.stderr
    assert "'mine'" in plugged.stdout, plugged.stdout
    print(f"without a plugin: {plain.stdout.strip()}; with one: {plugged.stdout.strip()}")
