"""The chain method: delayed-acceptance Metropolis-Hastings on a Gaussian process.

Christen and Fox (2005): the surrogate screens each proposal, and one run of the real model
corrects the acceptance ratio, so the chain samples the posterior of the log-likelihood and not
the surrogate. A proposal the surrogate rejects is never played and costs nothing, so the
generator loops inside until a point has to be played. It yields one point at a time, so a seed
gives the same points again whatever `parallel`.
"""

from __future__ import annotations

import math

import numpy as np
from pydantic import field_validator

from hydromodpy.errors import CalibrationError
from hydromodpy.options import Options, dev, expert, rises, user

from ..method import Answer, BudgetSpent, Method, Proposals, Trial
from ..parameters import Space


# %% options
class DaMhGpOptions(Options):
    """A delayed-acceptance Metropolis-Hastings chain screened by a GP."""

    ties = (rises("burn_in", "chain_length", why="the burn-in has to leave states of the chain"),)

    chain_length: int = expert(
        200, ge=1, description="States of the chain. A longer chain gives a smoother posterior."
    )
    burn_in: int = expert(
        20,
        ge=0,
        description="First states left out of the sample, while the chain walks to the zone of "
        "the good values.",
    )
    min_effective_size: int = expert(
        100,
        ge=0,
        description="Effective size under which the report says that the chain is too short for "
        "its sample to be trusted.",
    )
    step: float | dict[str, float] | None = expert(
        None,
        description="Width of a step of the walk on the scale of the search, one number or one "
        "per parameter by name.",
        unset="auto_step, at most auto_step_share of the bounds",
        examples=[{"K": 0.2, "Sy": 0.01}],
    )
    auto_step: float = expert(
        0.1,
        gt=0,
        description="Width of a step of the walk when step is unset, on the scale of the search. "
        "A wider step is accepted less often.",
    )
    auto_step_share: float = expert(
        0.25,
        gt=0,
        unit="-",
        description="Largest width of a step when step is unset, as a share of the bounds. Past "
        "it, most proposals fall outside them.",
    )
    n_init: int = expert(
        20, ge=2, description="Points of the design that trains the first surrogate."
    )
    retrain_every: int = expert(
        10,
        ge=1,
        description="New evaluations between two fits of the surrogate. A smaller value fits "
        "more often and screens better.",
    )
    noise: float | None = user(
        None,
        gt=0,
        description="Accuracy of the targets, where the cost is read as an RMSE and counts as "
        "one measurement.",
        unset="the log-likelihood of the targets",
        examples=[0.1],
    )
    full_mh_prob: float = expert(
        0.0,
        ge=0,
        le=1,
        unit="-",
        description="Share of proposals that skip the surrogate and are always played.",
    )
    thin: int = expert(
        1, ge=1, description="Keep one state of the sample out of this many, all of them at 1."
    )
    amplitude: float = dev(
        1.0, gt=0, description="First value of the variance of the kernel, before the fit."
    )
    amplitude_bounds: tuple[float, float] = dev(
        (1e-3, 1e3),
        description="Smallest and largest variance the fit of the kernel may take.",
    )
    length_share: float = dev(
        0.2,
        gt=0,
        unit="-",
        description="First value of the correlation length of the kernel, as a share of the "
        "bounds of each parameter.",
    )
    length_bounds: tuple[float, float] = dev(
        (1e-6, 1e6),
        description="Smallest and largest correlation length the fit may take, on the scale of "
        "the search.",
    )
    white_noise: float = dev(
        1e-6,
        gt=0,
        description="First value of the white noise of the kernel, on the normalized posterior.",
    )
    white_noise_bounds: tuple[float, float] = dev(
        (1e-10, 1e-2),
        description="Smallest and largest white noise the fit of the kernel may take.",
    )
    gp_noise_floor: float = dev(
        1e-8,
        gt=0,
        description="Value added to the diagonal of the regressor that screens the proposals, "
        "which keeps its matrix invertible.",
    )

    @field_validator("amplitude_bounds", "length_bounds", "white_noise_bounds")
    @classmethod
    def _bounds_rise(cls, value: tuple[float, float]) -> tuple[float, float]:
        """The bounds of the kernel are two positive numbers, the low one first."""
        if not 0 < value[0] < value[1]:
            raise ValueError(f"{value} is no [low, high] of two positive numbers")
        return value


# %% the pieces of a chain
def _step_vector(space: Space, options: DaMhGpOptions) -> np.ndarray:
    """The walk width on each parameter, on the scale of the search.

    Parameters
    ----------
    space : Space
        Parameters of the search.
    options : DaMhGpOptions
        Options of the method.

    Returns
    -------
    np.ndarray
        Width of a step on each parameter, (size,), on the scale of the search.

    Raises
    ------
    CalibrationError
        When `step` does not name the parameters or is not positive.
    """
    step = options.step
    if step is None:
        return np.minimum(options.auto_step, options.auto_step_share * space.width)
    if isinstance(step, dict):
        if set(step) != set(space.names):
            raise CalibrationError(
                f"step names {', '.join(step)} and the parameters are "
                f"{', '.join(space.names)}: give one number for each",
                code="E602",
            )
        vector = np.array([step[name] for name in space.names])
    else:
        vector = np.full(space.size, float(step))
    if np.any(vector <= 0):
        raise CalibrationError("step must be positive on every parameter", code="E602")
    return vector


def _log_post(trial: Trial, point: np.ndarray, space: Space, noise: float | None) -> float:
    """The log-posterior of a played point: log-likelihood plus the log-prior.

    Parameters
    ----------
    trial : Trial
        Trial of the played point. Set in `calibration.methods.chains.da_mh_gp`.
    point : np.ndarray
        Point on the scale of the search, (size,). Set in `calibration.methods.chains.da_mh_gp`.
    space : Space
        Parameters of the search.
    noise : float | None
        Accuracy of the targets as an RMSE, used when the score has no log-likelihood. From
        `DaMhGpOptions.noise`.

    Returns
    -------
    float
        Log-posterior, minus infinity for a failed trial.

    Raises
    ------
    CalibrationError
        When neither the score nor `noise` gives a likelihood.
    """
    if trial.failed:
        return -math.inf
    score = trial.score
    if score is not None and score.log_likelihood is not None:
        log_likelihood = score.log_likelihood
    elif noise is not None:
        log_likelihood = -0.5 * (trial.cost / noise) ** 2  # the cost is an RMSE
    else:
        raise CalibrationError(
            "da_mh_gp needs the accuracy of the targets: give log_likelihood in the score of "
            "each trial, or the noise option",
            code="E602",
        )
    return float(log_likelihood) + space.log_prior(point)


def _log_draw(rng: np.random.Generator) -> float:
    """log of a uniform draw, -inf at zero.

    Parameters
    ----------
    rng : np.random.Generator
        Random generator, the source of every draw.

    Returns
    -------
    float
        The logarithm.
    """
    draw = rng.random()
    return math.log(draw) if draw > 0.0 else -math.inf


def _effective_size(x: np.ndarray) -> float:
    """Effective size of one parameter, by the initial positive sequence of Geyer (1992).

    Parameters
    ----------
    x : np.ndarray
        Chain of one parameter, one dimension. Set in `calibration.methods.chains.da_mh_gp`.

    Returns
    -------
    float
        Effective number of samples.
    """
    n = x.size
    if n < 4:
        return float(n)
    centered = x - x.mean()
    size = 1 << (2 * n - 1).bit_length()
    spectrum = np.fft.rfft(centered, size)
    autocov = np.fft.irfft(spectrum * np.conjugate(spectrum), size)[:n] / n
    if autocov[0] <= 0:
        return float(n)
    rho = autocov / autocov[0]
    total = 0.0
    pair = 0
    while 2 * pair + 1 < n:
        gamma = rho[2 * pair] + rho[2 * pair + 1]
        if gamma <= 0:
            break
        total += gamma
        pair += 1
    tau = max(2.0 * total - 1.0, 1.0)
    return n / tau


# %% da_mh_gp
def da_mh_gp(
    space: Space, options: DaMhGpOptions, rng: np.random.Generator, budget: int
) -> Proposals:
    """Metropolis-Hastings with delayed acceptance on a GP of the log-posterior.

    Parameters
    ----------
    space : Space
        Parameters of the search.
    options : DaMhGpOptions
        Options of the method.
    rng : np.random.Generator
        Random generator, the source of every draw.
    budget : int
        Number of trials the method may ask for.

    Yields
    ------
    Proposals
        Generator of points that returns an `Answer` with the sample of the chain.

    Raises
    ------
    CalibrationError
        When scikit-learn is missing.
    """
    try:
        from sklearn.gaussian_process import GaussianProcessRegressor
        from sklearn.gaussian_process.kernels import RBF, ConstantKernel, WhiteKernel
    except ModuleNotFoundError as exc:
        raise CalibrationError(
            "da_mh_gp needs scikit-learn, carried by the base install: pip install hydromodpy",
            code="E602",
        ) from exc
    from scipy.stats import qmc

    seed = int(rng.integers(2**31))
    step = _step_vector(space, options)
    size = space.size

    def fit_gp(xs: np.ndarray, ys: np.ndarray) -> object | None:
        """Fit a Gaussian process to the log-posterior of the played points.

        Parameters
        ----------
        xs : np.ndarray
            Played points, (n, size), on the scale of the search. Set in
            `calibration.methods.chains.da_mh_gp`.
        ys : np.ndarray
            Log-posterior at each point, (n,). Set in `calibration.methods.chains.da_mh_gp`.

        Returns
        -------
        object | None
            The fitted regressor, None when the fit fails.
        """
        kernel = ConstantKernel(options.amplitude, options.amplitude_bounds) * RBF(
            options.length_share * space.width, options.length_bounds
        ) + WhiteKernel(options.white_noise, options.white_noise_bounds)
        gp = GaussianProcessRegressor(
            kernel=kernel, alpha=options.gp_noise_floor, normalize_y=True, random_state=seed
        )
        try:
            gp.fit(xs, ys)
        except Exception:  # a fit that fails screens nothing, the chain still runs
            return None
        return gp

    def gp_mean(gp: object | None, point: np.ndarray) -> float:
        """Predict the log-posterior of one point with the surrogate.

        Parameters
        ----------
        gp : object | None
            Regressor from `da_mh_gp.fit_gp`, None when the fit failed.
        point : np.ndarray
            Point on the scale of the search, (size,). Set in `calibration.methods.chains.da_mh_gp`.

        Returns
        -------
        float
            Predicted mean, 0 without a regressor.
        """
        if gp is None:
            return 0.0
        return float(gp.predict(np.atleast_2d(point))[0])

    sobol = qmc.Sobol(size, scramble=True, seed=seed)
    depth = int(np.ceil(np.log2(max(2, options.n_init))))
    design = space.from_unit(sobol.random_base2(depth)[: options.n_init])
    seen: list[Trial] = []
    chain: list[np.ndarray] = []
    chain_log_post: list[float] = []
    accepted = 0
    steps = 0
    settled = False
    try:
        trials = yield design
        seen += trials
        log_post = [
            _log_post(trial, point, space, options.noise)
            for trial, point in zip(trials, design, strict=False)
        ]
        trained = [
            (point, value)
            for point, value in zip(design, log_post, strict=False)
            if math.isfinite(value)
        ]
        if not trained:
            return Answer(settled=False, says="no trial of the design gave a score")
        xs = np.array([point for point, _ in trained])
        ys = np.array([value for _, value in trained])
        current = design[int(np.argmax(log_post))].copy()
        log_post_current = max(log_post)
        gp = fit_gp(xs, ys)
        mean_current = gp_mean(gp, current)
        new_evals = 0
        while steps < options.chain_length:
            chain.append(current.copy())
            chain_log_post.append(log_post_current)
            steps += 1
            proposal = current + rng.normal(0.0, step)
            if not space.holds(proposal):
                continue  # outside the bounds: rejected, costs nothing
            bypass = rng.random() < options.full_mh_prob
            mean_proposal = 0.0
            if not bypass:
                mean_proposal = gp_mean(gp, proposal)
                if _log_draw(rng) >= mean_proposal - mean_current:
                    continue  # the surrogate rejects: costs nothing
            (trial,) = yield proposal.reshape(1, -1)
            seen.append(trial)
            log_post_proposal = _log_post(trial, proposal, space, options.noise)
            if math.isfinite(log_post_proposal):
                new_evals += 1
                xs = np.vstack([xs, proposal])
                ys = np.append(ys, log_post_proposal)
            if bypass:
                log_alpha = log_post_proposal - log_post_current
            else:
                # Christen and Fox (2005): the true run corrects the surrogate's ratio.
                log_alpha = (log_post_proposal - log_post_current) - (mean_proposal - mean_current)
            if _log_draw(rng) < log_alpha:
                current, log_post_current = proposal, log_post_proposal
                mean_current = gp_mean(gp, current) if bypass else mean_proposal
                accepted += 1
            if new_evals >= options.retrain_every:
                gp = fit_gp(xs, ys)
                mean_current = gp_mean(gp, current)
                new_evals = 0
        settled = True
    except BudgetSpent:
        settled = False  # the budget ended first: return what the chain gave
    if not chain:
        return Answer(settled=False, says="the budget ended with the design, before the chain")
    sample = np.array(chain[options.burn_in :: options.thin])
    mode = chain[int(np.argmax(chain_log_post))]
    played = [t for t in seen if not t.failed]
    nearest = min(played, key=lambda t: float(np.linalg.norm(t.point - mode)), default=None)
    effective = min(_effective_size(sample[:, k]) for k in range(size)) if len(sample) else 0.0
    says = (
        f"acceptance rate {accepted / max(steps, 1):.2f}, "
        f"effective size of the worst parameter {effective:.0f}"
    )
    if effective < options.min_effective_size:
        says += (
            f", under {options.min_effective_size}: the chain is too short for its sample to be "
            "trusted"
        )
    return Answer(nearest, sample=sample, settled=settled, says=says)


METHODS = {"da_mh_gp": Method(da_mh_gp, DaMhGpOptions, walks=False)}
