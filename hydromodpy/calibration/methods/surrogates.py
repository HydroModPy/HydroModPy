"""The surrogate methods: an Optuna study driven trial by trial, and a GP mapping of the cost.

`optuna` streams: it yields one point and is told the trials that ended since, so its points
depend on the seed and on `parallel`. `gp_mapping` works in the unit cube of the bounds and
asks `batch_size` points per round, so a seed gives the same points again whatever `parallel`.
"""

from __future__ import annotations

from collections import deque
from typing import Literal

import numpy as np
from pydantic import Field

from hydromodpy.errors import CalibrationError
from hydromodpy.options import Options

from ..method import Answer, BudgetSpent, Method, Proposals, Trial, best_of
from ..parameters import Space


class OptunaOptions(Options):
    """An Optuna study in `minimize`, one trial asked at a time."""

    sampler: Literal["tpe", "random", "cmaes", "nsga"] = Field(
        "tpe", description="Sampler of the study, by the name Optuna gives it"
    )


def optuna(
    space: Space, options: OptunaOptions, rng: np.random.Generator, budget: int
) -> Proposals:
    """Ask Optuna for one point, tell it the trials that ended, repeat."""
    try:
        import optuna
    except ModuleNotFoundError as exc:
        raise CalibrationError(
            "optuna needs the optuna package, carried by the base install: pip install hydromodpy",
            code="E602",
        ) from exc
    if options.sampler == "cmaes":
        import importlib.util

        if importlib.util.find_spec("cmaes") is None:
            raise CalibrationError(
                "the cmaes sampler of optuna needs the cmaes package, carried by the "
                "'calibration' extra: pip install 'hydromodpy[calibration]'",
                code="E602",
            )
    samplers = {
        "tpe": optuna.samplers.TPESampler,
        "random": optuna.samplers.RandomSampler,
        "cmaes": optuna.samplers.CmaEsSampler,
        "nsga": optuna.samplers.NSGAIISampler,
    }
    kwargs: dict = {"seed": int(rng.integers(2**31))}
    if options.sampler == "tpe":
        # The trials asked but not told yet count as the worst so far, so the next points
        # do not land on them.
        kwargs["constant_liar"] = True
    # Optuna says in its own log that a study starts and that constant_liar is experimental. Its
    # log level and the warning filters are shared by the threads of the process, so they stay.
    study = optuna.create_study(direction="minimize", sampler=samplers[options.sampler](**kwargs))

    def ask_one() -> tuple[object, np.ndarray]:
        trial = study.ask()
        point = np.array(
            [
                trial.suggest_float(name, low, high)
                for name, low, high in zip(space.names, space.low, space.high, strict=True)
            ]
        )
        return trial, point

    trial, point = ask_one()
    pending = deque([trial])
    try:
        while True:
            trials = yield point.reshape(1, -1)
            for ended in trials:
                asked = pending.popleft()
                if ended.failed:
                    study.tell(asked, state=optuna.trial.TrialState.FAIL)
                else:
                    study.tell(asked, float(ended.cost))
            trial, point = ask_one()
            pending.append(trial)
    except BudgetSpent:
        return None


class GpMappingOptions(Options):
    """A Gaussian process of the cost, refined where it still promises an improvement."""

    n_init: int = Field(10, ge=1, description="Points of the first design, a Latin hypercube")
    ei_tol: float = Field(
        1e-6, ge=0, description="Promised improvement under which a round counts as flat"
    )
    ei_patience: int = Field(3, ge=1, description="Flat rounds in a row before the search stops")
    xi: float = Field(0.0, ge=0, description="Exploration margin of the expected improvement")
    kappa: float = Field(
        0.0, ge=0, description="When not zero, the acquisition is the LCB mu - kappa sigma"
    )
    alpha: float = Field(1e-6, gt=0, description="Noise floor of the regressor")
    batch_size: int = Field(1, ge=1, description="Points proposed per round, from the same fit")


ACQ_RESTARTS = 5
"""Starts of the L-BFGS-B maximisation of the acquisition function."""

ACQ_CLOUD = 512
"""Points where the acquisition is read first, to start from the best of them."""

DEDUPE = 1e-3
"""Two candidates closer than this in the unit cube are one point."""


def gp_mapping(
    space: Space, options: GpMappingOptions, rng: np.random.Generator, budget: int
) -> Proposals:
    """Fit a GP to the played points, propose where the acquisition is highest."""
    try:
        from sklearn.gaussian_process import GaussianProcessRegressor
        from sklearn.gaussian_process.kernels import RBF, ConstantKernel
    except ModuleNotFoundError as exc:
        raise CalibrationError(
            "gp_mapping needs scikit-learn, carried by the base install: pip install hydromodpy",
            code="E602",
        ) from exc
    from scipy.optimize import minimize
    from scipy.stats import norm, qmc

    seed = int(rng.integers(2**31))
    size = space.size
    box = [(0.0, 1.0)] * size

    def fit_gp(xs: np.ndarray, ys: np.ndarray) -> object | None:
        kernel = ConstantKernel(1.0, (1e-3, 1e3)) * RBF(np.ones(size), (1e-3, 1e3))
        gp = GaussianProcessRegressor(
            kernel=kernel,
            alpha=options.alpha,
            normalize_y=True,
            n_restarts_optimizer=2,
            random_state=seed,
        )
        try:
            gp.fit(xs, ys)
        except Exception:  # a fit that fails falls back to a random point
            return None
        return gp

    def promised(x: np.ndarray, gp: object, y_best: float) -> np.ndarray:
        """The improvement the surrogate still promises at `x`, to be maximised."""
        mu, sigma = gp.predict(np.atleast_2d(x), return_std=True)
        sigma = np.clip(np.asarray(sigma, dtype=float), 1e-12, None)
        if options.kappa != 0.0:
            return y_best - mu + options.kappa * sigma  # lower confidence bound
        improvement = y_best - mu - options.xi
        z = improvement / sigma
        ei = improvement * norm.cdf(z) + sigma * norm.pdf(z)
        return np.clip(np.where(sigma > 0.0, ei, 0.0), 0.0, None)

    def fit_costs(trials: list[Trial]) -> np.ndarray:
        """The costs to fit: a failed trial at the worst cost seen so far."""
        finite = [t.cost for t in trials if not t.failed]
        worst = max(finite) if finite else 1e12
        return np.array([t.cost if not t.failed else worst for t in trials])

    def fresh(played: list[np.ndarray]) -> np.ndarray:
        """A uniform point of the cube that is not one already played."""
        while True:
            point = rng.uniform(0.0, 1.0, size)
            if all(float(np.linalg.norm(point - other)) > DEDUPE for other in played):
                return point

    def propose(
        gp: object, y_best: float, played: list[np.ndarray]
    ) -> tuple[list[np.ndarray], float]:
        """The `batch_size` best distinct candidates, and the most the surrogate promises."""
        scored: list[tuple[np.ndarray, float]] = []
        # the promise is flat over most of the cube, where a descent would not move
        cloud = rng.uniform(0.0, 1.0, (ACQ_CLOUD, size))
        for start in cloud[np.argsort(-promised(cloud, gp, y_best))[:ACQ_RESTARTS]]:
            res = minimize(
                lambda x: -float(promised(x, gp, y_best)[0]),
                start,
                method="L-BFGS-B",
                bounds=box,
            )
            scored.append((np.clip(np.asarray(res.x, dtype=float), 0.0, 1.0), -float(res.fun)))
        scored.sort(key=lambda pair: pair[1], reverse=True)
        chosen: list[np.ndarray] = []
        for point, _ in scored:
            near = chosen + played
            if all(float(np.linalg.norm(point - other)) > DEDUPE for other in near):
                chosen.append(point)
            if len(chosen) >= options.batch_size:
                break
        while len(chosen) < options.batch_size:
            chosen.append(fresh(chosen + played))
        return chosen, scored[0][1]

    design = qmc.LatinHypercube(size, seed=seed).random(options.n_init)
    seen: list[Trial] = []
    played: list[np.ndarray] = []
    try:
        trials = yield space.from_unit(design)
        seen += trials
        played += list(design[: len(trials)])
        gp = fit_gp(np.array(played), fit_costs(seen))
        flat = 0
        while True:
            scored = [t.cost for t in seen if not t.failed]
            y_best = min(scored) if scored else 1e12
            if gp is None:
                points = [fresh(played) for _ in range(options.batch_size)]
                value = 0.0
            else:
                points, value = propose(gp, y_best, played)
            trials = yield space.from_unit(np.array(points))
            seen += trials
            played += points[: len(trials)]
            gp = fit_gp(np.array(played), fit_costs(seen))
            flat = flat + 1 if value < options.ei_tol else 0
            if flat >= options.ei_patience:
                return Answer(best_of(seen))  # the surrogate promises nothing new
    except BudgetSpent:
        return Answer(best_of(seen), settled=False)


METHODS = {
    "optuna": Method(optuna, OptunaOptions, streams=True),
    "gp_mapping": Method(gp_mapping, GpMappingOptions),
}
