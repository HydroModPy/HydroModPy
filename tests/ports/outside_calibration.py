"""What an outside package brings to a calibration: a search method and a kind of target."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

import numpy as np
from pydantic import Field

from hydromodpy.budget import RELEASE_TERMS
from hydromodpy.calibration import Answer, Method
from hydromodpy.calibration.targets import Kind, Misfit, TargetOptions
from hydromodpy.options import Options


def middle(space, options, rng, budget):
    """Play the middle of the bounds and stop."""
    (trial,) = yield (space.low + space.high)[None, :] / 2.0
    return Answer(trial)


MIDDLE = Method(middle, Options)


class WetTarget(TargetOptions):
    """The share of the cells whose water table reaches the ground."""

    kind: Literal["wet"] = "wet"
    observed: float = Field(description="Share of the cells, between 0 and 1.")
    metric: Literal["gap"] = "gap"


@dataclass(frozen=True)
class ReadyWet:
    """The share to reach."""

    options: WetTarget
    accuracy: float = 0.02
    needs: frozenset[str] = frozenset(RELEASE_TERMS)
    solves: bool = True
    size: int = 1

    def table(self) -> Any:
        """The one number to reach."""
        import pandas as pd

        undated = np.array(["NaT"], dtype="datetime64[ns]")
        return pd.DataFrame(
            {"station": ["wet"], "time": undated, "observed": [self.options.observed]}
        )


def score_wet(ready: ReadyWet, model, outputs) -> Misfit:
    """The gap between the two shares, negative when the model is too dry."""
    wet = float(np.mean(np.abs(outputs.field("groundwater_release")[-1]) > 0.0))
    signed = wet - ready.options.observed
    return Misfit(abs(signed), signed=signed, simulated=np.array([wet]))


WET = Kind(
    WetTarget,
    lambda name, options, scene: ReadyWet(options),
    score_wet,
    has_unit=lambda metric: True,
    signed=lambda metric: True,
)
