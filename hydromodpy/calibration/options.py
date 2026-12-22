"""[calibration]: what to look for, what to compare, and in which order.

Three words are enough. `parameters` are the unknowns with their bounds, `targets` are the
measurements the model has to match, and `phases` are the steps of the search when it takes several.
Without `phases`, every parameter is fitted together on every target.
"""

from __future__ import annotations

from functools import reduce
from operator import or_
from typing import Annotated, Any, Literal

from pydantic import Field, PositiveInt, field_validator, model_validator

from hydromodpy.options import FolderName, Options
from hydromodpy.solvers.transport import Duration

from .targets import KINDS, Period, kind_of

Target = Annotated[
    reduce(or_, (kind.Options for kind in KINDS.values())), Field(discriminator="kind")
]
"""A table of [calibration.targets], read by the options of its kind."""


class ParameterOptions(Options):
    """[calibration.parameters.<name>] one unknown: the key it writes, its bounds, how it is searched.

    On a table of sites, a parameter has by default one value per site. `across = "shared"` gives one
    value to all of them, `classes = "geology"` one value per class of this column, and
    `along = "slope"` a straight line in the column, on the scale of the search.
    """

    choices = ({"across": (), "classes": (), "along": ()},)

    bounds: tuple[float | str, float | str] | None = Field(
        None,
        description='Low and high value, with their unit: ["1e-7 m/s", "1e-3 m/s"]. Unset: the '
        "columns <name>_min and <name>_max of the sites.",
    )
    key: str | None = Field(
        None,
        description="Key of the project it writes. Unset: model.<name>, model.K for K. A map or "
        "zones move together with model.K.factor.",
    )
    scale: Literal["linear", "log"] = Field(
        "linear", description="How the search walks between the bounds, log for a conductivity."
    )
    prior: Literal["uniform", "normal"] = Field(
        "uniform",
        description="Where the first points are drawn, on the scale of the search: evenly, or "
        "around the middle with the bounds at three standard deviations.",
    )
    start: float | str | None = Field(
        None, description="First value tried by a local method. Unset: the middle of the bounds."
    )
    across: Literal["independent", "shared"] | None = Field(
        None, description="One value per site, or one for all of them. Unset: one per site."
    )
    classes: str | None = Field(
        None, description="Column of the sites whose classes have one value each."
    )
    along: str | None = Field(
        None, description="Column of numbers the value follows in a straight line."
    )


class PhaseOptions(Options):
    """[[calibration.phases]] one step: some parameters, on some targets, by one method.

    The values found are kept for the next phases, unless `keep_fixed` is false.
    """

    name: FolderName = Field(description="Name of the phase and of its folder.")
    parameters: list[str] = Field(min_length=1, description="Parameters this phase looks for.")
    targets: list[str] | dict[str, float] = Field(
        min_length=1, description="Targets it compares, or { name = weight }."
    )
    method: str | dict[str, Any] | None = Field(
        None, description='A search method, or { name = "lhs_zoom", levels = [8, 6] }.'
    )
    max_trials: PositiveInt | Literal["auto"] | None = Field(
        None, description="Largest number of trials."
    )
    bounds: dict[str, tuple[float | str, float | str]] = Field(
        default_factory=dict, description="Narrower bounds for this phase."
    )
    regime: Literal["steady", "transient"] | None = Field(
        None, description="Regime of the runs of this phase. Unset: the one of [run]."
    )
    set: dict[str, Any] = Field(
        default_factory=dict,
        description='Keys of the project this phase changes: { "run.step" = "1 month" }.',
    )
    period: Period | None = Field(None, description="Days compared. Unset: the ones above.")
    check_period: Period | None = Field(None, description="Days scored and not fitted.")
    after: str | None = Field(
        None, description="Phase that has to end by its own rule before this one starts."
    )
    keep_fixed: bool = Field(True, description="Give the values found to the next phases.")
    keep: Literal["best", "all", "none"] | PositiveInt | None = Field(
        None,
        description="Trials kept as runs. Unset: the ones of [calibration] for the last phase, "
        "none for the others.",
    )


class CalibrationOptions(Options):
    """[calibration] the search of the parameters that make a model look like what was measured."""

    name: FolderName | None = Field(
        None,
        description="Name of the session, a folder under sessions/. Unset: <run>_calibration.",
    )
    parameters: dict[FolderName, ParameterOptions] = Field(
        min_length=1, description="The unknowns."
    )
    targets: dict[FolderName, Target] = Field(min_length=1, description="What is compared.")
    phases: list[PhaseOptions] = Field(
        default_factory=list, description="The steps of the search, in their order."
    )
    method: str | dict[str, Any] | None = Field(
        None,
        description="Search method. Unset: bisection for one parameter on a stream network, else "
        "scipy_nelder_mead.",
    )
    max_trials: PositiveInt | Literal["auto"] = Field(
        "auto", description="Largest number of trials. auto: what the method needs, else 100."
    )
    seed: int = Field(0, ge=0, description="The same seed gives the same trials.")
    parallel: int = Field(1, ge=1, description="Trials played at once, each in its own process.")
    period: Period | None = Field(None, description="Days compared. Unset: the whole run.")
    check_period: Period | None = Field(
        None, description="Days scored beside, which the search does not see."
    )
    keep: Literal["best", "all", "none"] | PositiveInt = Field(
        "best", description="Trials kept as runs: the best one, this number of best ones, or all."
    )
    max_budget_error: float = Field(
        1.0,
        gt=0,
        description="A trial whose water budget is off by more than this, in percent, counts as failed.",
    )
    trial_limit: Duration | None = Field(
        None, gt=0, description='Time one trial may take, "10 min". It fails past it.'
    )
    weight: float = Field(
        1.0, gt=0, description="Share of a site in the cost, when sites share a parameter."
    )
    uncertainty: bool = Field(
        True, description="One more solve per parameter at the end, for the width of each value."
    )
    fixed_range: dict[str, tuple[float | str, float | str]] = Field(
        default_factory=dict,
        description='Plausible range of keys that are not fitted: { "model.Ss" = [1e-6, 1e-4] }. '
        "Two more solves each say how far the fitted values would move.",
    )

    @field_validator("targets", mode="before")
    @classmethod
    def _the_kind_of_each(cls, tables: Any) -> Any:
        """Write the kind of a target that leaves it out, so the right class reads it."""
        if not isinstance(tables, dict):
            return tables
        for name, table in tables.items():
            if isinstance(table, dict) and kind_of(table) not in KINDS:
                raise ValueError(f"{name}: no kind {kind_of(table)}, use {', '.join(KINDS)}")
        return {
            name: {"kind": kind_of(table)} | table if isinstance(table, dict) else table
            for name, table in tables.items()
        }

    @model_validator(mode="after")
    def _the_phases_name_what_exists(self) -> CalibrationOptions:
        seen: list[str] = []
        for phase in self.phases:
            where = f"phase {phase.name}"
            if phase.name in seen:
                raise ValueError(f"{where} is written twice")
            for what, names, known in (
                ("parameter", phase.parameters, self.parameters),
                ("target", phase.targets, self.targets),
                ("parameter", phase.bounds, phase.parameters),
            ):
                for name in names:
                    if name not in known:
                        raise ValueError(
                            f"{where} names the {what} {name}, there is {', '.join(known)}"
                        )
            if phase.after is not None and phase.after not in seen:
                raise ValueError(f"{where} comes after {phase.after}, which is no phase before it")
            seen.append(phase.name)
        unused = set(self.parameters) - {p for phase in self.phases for p in phase.parameters}
        if self.phases and unused:
            raise ValueError(f"no phase looks for {', '.join(sorted(unused))}, remove it")
        return self

    def steps(self) -> list[PhaseOptions]:
        """The phases, or the single one that fits everything together."""
        if self.phases:
            return self.phases
        return [
            PhaseOptions(name="all", parameters=list(self.parameters), targets=list(self.targets))
        ]


def method_of(written: str | dict[str, Any] | None) -> tuple[str | None, dict[str, Any]]:
    """The name of a method and its options, from either way to write them."""
    if written is None or isinstance(written, str):
        return written, {}
    options = dict(written)
    if "name" not in options:
        raise ValueError(f"the method {written} has no name, write name = ...")
    return options.pop("name"), options
