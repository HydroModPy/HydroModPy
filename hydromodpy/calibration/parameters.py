"""The parameters a calibration looks for, and the space a search method walks in.

A parameter has two bounds and a scale. On a `log` scale the search walks in log10 of the value, so
a conductivity between 1e-7 and 1e-3 m/s is four decades wide and each decade counts the same. On a
`linear` scale it walks in the value itself. A method only sees points of this space, one number per
parameter in the order of `Space.names`; the model only sees values in SI.

The prior says where the first points are drawn, on the scale of the search: evenly between the
bounds (`uniform`), or around their middle (`normal`, whose bounds are at `deviations` standard
deviations, three by default).
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

import numpy as np

from hydromodpy.errors import ConfigError

SAME_VALUE_DIGITS = 12
"""Two values that agree on these digits are one value: the text of a TOML loses the last ones."""


@dataclass(frozen=True)
class Parameter:
    """One unknown: its bounds in SI, how the search walks between them, and where it starts."""

    low: float
    high: float
    scale: Literal["linear", "log"] = "linear"
    prior: Literal["uniform", "normal"] = "uniform"
    start: float | None = None  # first value a local method tries, the middle when None
    unit: str = ""
    deviations: float = 3.0  # standard deviations of a normal prior from its middle to a bound

    def __post_init__(self) -> None:
        if not (math.isfinite(self.low) and math.isfinite(self.high) and self.low < self.high):
            raise ConfigError(
                f"the bounds [{self.low:g}, {self.high:g}] are not a low then a high value",
                code="E101",
            )
        if self.scale == "log" and self.low <= 0:
            raise ConfigError(
                f"a log scale needs positive bounds, the low one is {self.low:g}: raise it or use "
                'scale = "linear"',
                code="E101",
            )
        if self.start is not None and not self.low <= self.start <= self.high:
            raise ConfigError(
                f"the search starts at {self.start:g}, outside the bounds [{self.low:g}, "
                f"{self.high:g}]",
                code="E101",
            )

    def forward(self, value: float) -> float:
        """The value on the scale of the search."""
        return math.log10(value) if self.scale == "log" else float(value)

    def back(self, position: float) -> float:
        """The SI value of a position on the scale of the search, kept inside the bounds."""
        value = 10.0**position if self.scale == "log" else float(position)
        return min(max(value, self.low), self.high)


@dataclass(frozen=True)
class Space:
    """The parameters of one search, in their order. A point is an array with one number for each."""

    parameters: dict[str, Parameter]

    def __post_init__(self) -> None:
        if not self.parameters:
            raise ConfigError("a calibration needs one parameter at least", code="E101")

    @property
    def names(self) -> tuple[str, ...]:
        """The names of the parameters, which is the order of a point."""
        return tuple(self.parameters)

    @property
    def size(self) -> int:
        """The number of parameters."""
        return len(self.parameters)

    @property
    def low(self) -> np.ndarray:
        """The low bounds, on the scale of the search."""
        return np.array([p.forward(p.low) for p in self.parameters.values()])

    @property
    def high(self) -> np.ndarray:
        """The high bounds, on the scale of the search."""
        return np.array([p.forward(p.high) for p in self.parameters.values()])

    @property
    def width(self) -> np.ndarray:
        """The distance between the bounds, on the scale of the search."""
        return self.high - self.low

    def start(self) -> np.ndarray:
        """Where a local method starts: the start of each parameter, else the middle of its bounds."""
        middle = 0.5 * (self.low + self.high)
        given = [p.start for p in self.parameters.values()]
        return np.array(
            [
                m if s is None else p.forward(s)
                for p, m, s in zip(self.parameters.values(), middle, given, strict=True)
            ]
        )

    def draw(self, n: int, rng: np.random.Generator) -> np.ndarray:
        """`n` independent points of the prior, (n, size)."""
        return self.from_unit(rng.random((n, self.size)))

    def from_unit(self, unit: np.ndarray) -> np.ndarray:
        """Points of the unit cube, (n, size), laid on the prior: a Latin hypercube for instance."""
        unit = np.atleast_2d(np.asarray(unit, dtype=float))
        out = self.low + unit * self.width
        for k, parameter in enumerate(self.parameters.values()):
            if parameter.prior == "normal":
                from scipy.stats import truncnorm

                sigmas = parameter.deviations
                deviations = truncnorm.ppf(unit[:, k], -sigmas, sigmas)
                middle, spread = 0.5 * (self.low + self.high), self.width / 2 / sigmas
                out[:, k] = middle[k] + deviations * spread[k]
        return out

    def to_unit(self, point: np.ndarray) -> np.ndarray:
        """Where a point of the space is in the unit cube, the inverse of `from_unit`."""
        out = (np.asarray(point, dtype=float) - self.low) / self.width
        for k, parameter in enumerate(self.parameters.values()):
            if parameter.prior == "normal":
                from scipy.stats import truncnorm

                sigmas = parameter.deviations
                out[k] = truncnorm.cdf((2.0 * out[k] - 1.0) * sigmas, -sigmas, sigmas)
        return out

    def log_prior(self, point: np.ndarray) -> float:
        """The logarithm of the prior density up to a constant, -inf outside the bounds."""
        point = np.asarray(point, dtype=float)
        if not self.holds(point):
            return -math.inf
        normal = np.array([p.prior == "normal" for p in self.parameters.values()])
        sigmas = np.array([p.deviations for p in self.parameters.values()])
        spread = self.width / 2 / sigmas
        deviations = (point - 0.5 * (self.low + self.high)) / spread
        return float(-0.5 * np.sum(deviations[normal] ** 2))

    def holds(self, point: np.ndarray) -> bool:
        """Whether a point is inside the bounds."""
        return bool(np.all((point >= self.low) & (point <= self.high)))

    def clip(self, points: np.ndarray) -> np.ndarray:
        """The points brought back inside the bounds."""
        return np.clip(points, self.low, self.high)

    def values(self, point: np.ndarray) -> dict[str, float]:
        """The SI value of each parameter at a point."""
        positions = np.asarray(point, dtype=float).ravel()
        return {
            name: float(p.back(x))
            for (name, p), x in zip(self.parameters.items(), positions, strict=True)
        }

    def point(self, values: Mapping[str, float]) -> np.ndarray:
        """The point of a set of SI values."""
        return np.array([p.forward(values[name]) for name, p in self.parameters.items()])


def rounded(values: Mapping[str, float]) -> dict[str, float]:
    """The values at the digits two equal trials share, to recognize a point already solved."""
    return {name: float(f"{v:.{SAME_VALUE_DIGITS - 1}e}") for name, v in values.items()}
