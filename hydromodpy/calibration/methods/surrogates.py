"""The surrogate methods: an Optuna study driven trial by trial, and a GP mapping of the cost.

`optuna` streams: it yields one point and is told the trials that ended since, so its points
depend on the seed and on `parallel`. `gp_mapping` works in the unit cube of the bounds and
asks `batch_size` points per round, so a seed gives the same points again whatever `parallel`.
"""

from __future__ import annotations

from collections import deque
from typing import Literal

import numpy as np
from pydantic import field_validator

from hydromodpy.errors import CalibrationError
from hydromodpy.options import Options, dev, expert

from ..method import FAILED_COST, Answer, BudgetSpent, Method, Proposals, Trial, best_of
from ..parameters import Space


# %% optuna
class OptunaOptions(Options):
    """An Optuna study in `minimize`, one trial asked at a time."""

    sampler: Literal["tpe", "random", "cmaes", "nsga"] = expert(
        "tpe",
        description="Sampler of the study, by the name Optuna gives it. Its own numbers are the "
        "defaults of Optuna.",
    )


def optuna(
    space: Space, options: OptunaOptions, rng: np.random.Generator, budget: int
) -> Proposals:
    """Ask Optuna for one point, tell it the trials that ended, repeat.

    Parameters
    ----------
    space : Space
        Parameters of the search.
    options : OptunaOptions
        Options of the method.
    rng : np.random.Generator
        Random generator, the source of every draw.
    budget : int
        Number of trials the method may ask for.

    Yields
    ------
    Proposals
        Generator that yields one point at a time.

    Raises
    ------
    CalibrationError
        When optuna, or cmaes for its sampler, is missing.
    """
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
        """Ask the study for one point.

        Returns
        -------
        trial : object
            Optuna trial, to be told its cost later.
        point : np.ndarray
            Its point, (size,), on the scale of the search.
        """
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


# %% gp_mapping
class GpMappingOptions(Options):
    """A Gaussian process of the cost, refined where it still promises an improvement."""

    n_init: int = expert(10, ge=1, description="Points of the first design, a Latin hypercube.")
    ei_tol: float = expert(
        1e-6,
        ge=0,
        description="Promised improvement of the cost under which a round counts as flat.",
    )
    ei_patience: int = expert(3, ge=1, description="Flat rounds in a row before the search stops.")
    xi: float = expert(
        0.0,
        ge=0,
        description="Exploration margin of the expected improvement. A larger one tries points "
        "farther from the best.",
    )
    kappa: float = expert(
        0.0,
        ge=0,
        description="When not zero, the acquisition is the lower confidence bound "
        "mu - kappa sigma instead of the expected improvement.",
    )
    alpha: float = dev(
        1e-6,
        gt=0,
        description="Value added to the diagonal of the regressor, the noise of the costs.",
    )
    batch_size: int = expert(1, ge=1, description="Points proposed per round, from the same fit.")
    amplitude: float = dev(
        1.0, gt=0, description="First value of the variance of the kernel, before the fit."
    )
    amplitude_bounds: tuple[float, float] = dev(
        (1e-3, 1e3),
        description="Smallest and largest variance the fit of the kernel may take.",
    )
    length: float = dev(
        1.0,
        gt=0,
        unit="-",
        description="First value of the correlation length of the kernel, as a share of the "
        "bounds of each parameter.",
    )
    length_bounds: tuple[float, float] = dev(
        (1e-3, 1e3),
        unit="-",
        description="Smallest and largest correlation length the fit may take, as shares of the "
        "bounds.",
    )
    kernel_restarts: int = dev(
        2,
        ge=0,
        description="Fresh starts of the fit of the kernel, beside the first one. More of them "
        "find a better fit and take longer.",
    )
    acquisition_cloud: int = dev(
        512, ge=1, description="Points where the acquisition is read first, to find its peaks."
    )
    acquisition_starts: int = dev(
        5,
        ge=1,
        description="Best points of the cloud from which L-BFGS-B climbs the acquisition.",
    )
    same_point_distance: float = dev(
        1e-3,
        gt=0,
        le=0.01,
        unit="-",
        description="Two candidates closer than this, as a share of the bounds, are one point. "
        "A large one leaves no room after many trials.",
    )

    @field_validator("amplitude_bounds", "length_bounds")
    @classmethod
    def _bounds_rise(cls, value: tuple[float, float]) -> tuple[float, float]:
        """The bounds of the kernel are two positive numbers, the low one first."""
        if not 0 < value[0] < value[1]:
            raise ValueError(f"{value} is no [low, high] of two positive numbers")
        return value


def gp_mapping(
    space: Space, options: GpMappingOptions, rng: np.random.Generator, budget: int
) -> Proposals:
    """Fit a GP to the played points, propose where the acquisition is highest.

    Parameters
    ----------
    space : Space
        Parameters of the search.
    options : GpMappingOptions
        Options of the method.
    rng : np.random.Generator
        Random generator, the source of every draw.
    budget : int
        Number of trials the method may ask for.

    Yields
    ------
    Proposals
        Generator of one batch at a time that returns an `Answer`.

    Raises
    ------
    CalibrationError
        When scikit-learn is missing.
    """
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
        """Fit a Gaussian process to the costs of the played points.

        Parameters
        ----------
        xs : np.ndarray
            Played points in the unit cube of the bounds, (n, size). Set in
            `calibration.methods.surrogates.gp_mapping`.
        ys : np.ndarray
            Cost at each point, (n,). From `calibration.methods.surrogates.gp_mapping.fit_costs`.

        Returns
        -------
        object | None
            The fitted regressor, None when the fit fails.
        """
        kernel = ConstantKernel(options.amplitude, options.amplitude_bounds) * RBF(
            np.full(size, options.length), options.length_bounds
        )
        gp = GaussianProcessRegressor(
            kernel=kernel,
            alpha=options.alpha,
            normalize_y=True,
            n_restarts_optimizer=options.kernel_restarts,
            random_state=seed,
        )
        try:
            gp.fit(xs, ys)
        except Exception:  # a fit that fails falls back to a random point
            return None
        return gp

    def promised(x: np.ndarray, gp: object, y_best: float) -> np.ndarray:
        """The improvement the surrogate still promises at `x`, to be maximised.

        Parameters
        ----------
        x : np.ndarray
            Points in the unit cube of the bounds, (size,) or (n, size).
        gp : object
            Regressor from `gp_mapping.fit_gp`.
        y_best : float
            Least cost scored so far. Set in `calibration.methods.surrogates.gp_mapping`.

        Returns
        -------
        np.ndarray
            One value per point, the expected improvement or with `kappa` the confidence bound gain.
        """
        mu, sigma = gp.predict(np.atleast_2d(x), return_std=True)
        sigma = np.clip(np.asarray(sigma, dtype=float), 1e-12, None)
        if options.kappa != 0.0:
            return y_best - mu + options.kappa * sigma  # lower confidence bound
        improvement = y_best - mu - options.xi
        z = improvement / sigma
        ei = improvement * norm.cdf(z) + sigma * norm.pdf(z)
        return np.clip(np.where(sigma > 0.0, ei, 0.0), 0.0, None)

    def fit_costs(trials: list[Trial]) -> np.ndarray:
        """The costs to fit: a failed trial at the worst cost seen so far.

        Parameters
        ----------
        trials : list[Trial]
            Played trials. Set in `calibration.methods.surrogates.gp_mapping`.

        Returns
        -------
        np.ndarray
            One cost per trial.
        """
        finite = [t.cost for t in trials if not t.failed]
        worst = max(finite) if finite else FAILED_COST
        return np.array([t.cost if not t.failed else worst for t in trials])

    def fresh(played: list[np.ndarray]) -> np.ndarray:
        """A uniform point of the cube that is not one already played.

        The played points may leave no room, so the last draw is kept after many.

        Parameters
        ----------
        played : list[np.ndarray]
            Points already played, in the unit cube of the bounds. Set in
            `calibration.methods.surrogates.gp_mapping` or
            `calibration.methods.surrogates.gp_mapping.propose`.

        Returns
        -------
        np.ndarray
            Point in the unit cube, (size,).
        """
        for _ in range(options.acquisition_cloud):
            point = rng.uniform(0.0, 1.0, size)
            apart = options.same_point_distance
            if all(float(np.linalg.norm(point - other)) > apart for other in played):
                break
        return point

    def propose(
        gp: object, y_best: float, played: list[np.ndarray]
    ) -> tuple[list[np.ndarray], float]:
        """The `batch_size` best distinct candidates, and the most the surrogate promises.

        Parameters
        ----------
        gp : object
            Regressor from `gp_mapping.fit_gp`.
        y_best : float
            Least cost scored so far. Set in `calibration.methods.surrogates.gp_mapping`.
        played : list[np.ndarray]
            Points already played, in the unit cube of the bounds. Set in
            `calibration.methods.surrogates.gp_mapping`.

        Returns
        -------
        points : list[np.ndarray]
            The `batch_size` candidates in the unit cube.
        value : float
            Largest promise of the surrogate.
        """
        scored: list[tuple[np.ndarray, float]] = []
        # the promise is flat over most of the cube, where a descent would not move
        cloud = rng.uniform(0.0, 1.0, (options.acquisition_cloud, size))
        for start in cloud[np.argsort(-promised(cloud, gp, y_best))[: options.acquisition_starts]]:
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
            apart = options.same_point_distance
            if all(float(np.linalg.norm(point - other)) > apart for other in near):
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
            y_best = min(scored) if scored else FAILED_COST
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


# %% registry
METHODS = {
    "optuna": Method(optuna, OptunaOptions, streams=True),
    "gp_mapping": Method(gp_mapping, GpMappingOptions),
}
