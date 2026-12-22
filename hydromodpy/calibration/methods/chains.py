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
from pydantic import Field, model_validator

from hydromodpy.errors import CalibrationError
from hydromodpy.options import Options

from ..method import Answer, BudgetSpent, Method, Proposals, Trial
from ..parameters import Space

GP_ALPHA = 1e-8
"""Noise floor of the regressor that screens the proposals."""

ESS_WARNING = 100
"""Effective size under which the chain is too short for its sample to be trusted."""


STEP = 0.1
"""Walk width on each parameter, on the scale of the search."""

STEP_SHARE = 0.25
"""The largest walk width, as a share of the bounds: past it most proposals fall outside."""


class DaMhGpOptions(Options):
    """A delayed-acceptance Metropolis-Hastings chain screened by a GP."""

    chain_length: int = Field(200, ge=1, description="States of the chain")
    burn_in: int = Field(20, ge=0, description="First states left out of the sample")
    step: float | dict[str, float] | None = Field(
        None,
        description="Width of a step of the walk, one number or one per parameter by name. "
        "Unset, 0.1, less on narrow bounds",
    )
    n_init: int = Field(
        20, ge=2, description="Points of the design that trains the first surrogate"
    )
    retrain_every: int = Field(
        10, ge=1, description="New evaluations between two fits of the surrogate"
    )
    noise: float | None = Field(
        None,
        gt=0,
        description="Accuracy of the targets, where the cost is read as an RMSE and counts as "
        "one measurement",
    )
    full_mh_prob: float = Field(
        0.0, ge=0, le=1, description="Share of proposals that skip the surrogate"
    )
    thin: int = Field(1, ge=1, description="Keep every thin-th state of the sample")

    @model_validator(mode="after")
    def _the_chain_outlives_its_burn_in(self) -> DaMhGpOptions:
        if self.burn_in >= self.chain_length:
            raise ValueError(
                f"burn_in {self.burn_in} leaves nothing of a chain of {self.chain_length} states"
            )
        return self


def _step_vector(space: Space, options: DaMhGpOptions) -> np.ndarray:
    """The walk width on each parameter, on the scale of the search."""
    step = options.step
    if step is None:
        return np.minimum(STEP, STEP_SHARE * space.width)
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
    """The log-posterior of a played point: log-likelihood plus the log-prior."""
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
    """log of a uniform draw, -inf at zero."""
    draw = rng.random()
    return math.log(draw) if draw > 0.0 else -math.inf


def _effective_size(x: np.ndarray) -> float:
    """Effective size of one parameter, by the initial positive sequence of Geyer (1992)."""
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


def da_mh_gp(
    space: Space, options: DaMhGpOptions, rng: np.random.Generator, budget: int
) -> Proposals:
    """Metropolis-Hastings with delayed acceptance on a GP of the log-posterior."""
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
        kernel = ConstantKernel(1.0, (1e-3, 1e3)) * RBF(
            0.2 * space.width, (1e-6, 1e6)
        ) + WhiteKernel(1e-6, (1e-10, 1e-2))
        gp = GaussianProcessRegressor(
            kernel=kernel, alpha=GP_ALPHA, normalize_y=True, random_state=seed
        )
        try:
            gp.fit(xs, ys)
        except Exception:  # a fit that fails screens nothing, the chain still runs
            return None
        return gp

    def gp_mean(gp: object | None, point: np.ndarray) -> float:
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
    if effective < ESS_WARNING:
        says += ", under 100: the chain is too short for its sample to be trusted"
    return Answer(nearest, sample=sample, settled=settled, says=says)


METHODS = {"da_mh_gp": Method(da_mh_gp, DaMhGpOptions)}
