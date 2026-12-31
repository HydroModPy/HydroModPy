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

from hydromodpy.options import FolderName, Numbers, Options, dev, expert, user
from hydromodpy.solvers.transport import Duration

from .search import StoppingNumbers
from .targets import KINDS, Period, kind_of
from .uncertainty import WidthNumbers

Target = Annotated[
    reduce(or_, (kind.Options for kind in KINDS.values())), Field(discriminator="kind")
]
"""A table of [calibration.targets], read by the options of its kind."""


# %% the numbers of a session
class ReportNumbers(Numbers):
    """[calibration.report] what a session says and keeps of its trials."""

    at_bound_share: float = expert(
        1e-3,
        ge=0,
        lt=0.5,
        unit="-",
        description="A fitted value within this share of its range from a bound is reported as "
        "on the bound: the best value may be outside.",
    )
    recharge_tolerance: float = dev(
        1e-6,
        ge=0,
        unit="-",
        description="Relative change of the mean recharge between two trials under which they "
        "count as the same one. Past it, the report warns that K goes with the recharge.",
    )
    good_cost_share: float = expert(
        0.1,
        ge=0,
        unit="-",
        description="A trial is as good as the best one when its cost is above it by this share "
        "at most. The report gives the values of these trials, and the starts that ended so.",
    )
    apart_share: float = expert(
        0.1,
        gt=0,
        lt=1,
        unit="-",
        description="Two starts found two answers when a parameter differs by more than this "
        "share of its bounds, on the scale of the search.",
    )
    kept_draws: int = dev(
        1000,
        ge=1,
        description="Most draws of a posterior sample a session keeps, taken evenly along the "
        "chain.",
    )


class MemoryNumbers(Numbers):
    """[calibration.memory] what each process keeps between two trials."""

    cases_held: int = expert(
        4,
        ge=1,
        description="Catchments a process holds ready at once, the last ones it played. Fewer "
        "take less memory and read the disk more often.",
    )
    inputs_held: int = expert(
        2,
        ge=1,
        description="Catchments whose site and data a process holds, for the next phase.",
    )


# %% parameters and phases
class ParameterOptions(Options):
    """[calibration.parameters.<name>] one unknown: the key it writes, its bounds, how it is searched.

    On a table of sites, a parameter has by default one value per site. `across = "shared"` gives one
    value to all of them, `classes = "geology"` one value per class of this column, and
    `along = "slope"` a straight line in the column, on the scale of the search.
    """

    choices = ({"across": (), "classes": (), "along": ()},)

    bounds: tuple[float | str, float | str] | None = user(
        None,
        description='Low and high value, with their unit: ["1e-7 m/s", "1e-3 m/s"].',
        unset="the columns <name>_min and <name>_max of the sites",
        examples=[["1e-7 m/s", "1e-3 m/s"]],
    )
    key: str | None = expert(
        None,
        description="Key of the project it writes. A map or zones move together with "
        "model.K.factor.",
        unset="the quantity of this name in the project: model.K for K, model.soil.capacity for "
        "capacity",
        examples=["model.K.factor"],
    )
    scale: Literal["linear", "log"] | None = user(
        None,
        description="How the search walks between the bounds, log for a conductivity.",
        unset="the one of the quantity: log for K, Sy, Ss, a thickness or a leakance, else linear",
        examples=["log"],
    )
    prior: Literal["uniform", "normal"] = expert(
        "uniform",
        description="Where the first points are drawn, on the scale of the search: evenly, or "
        "around the middle with the bounds at prior_deviations standard deviations.",
    )
    prior_deviations: float = expert(
        3.0,
        gt=0,
        unit="-",
        description="Standard deviations of a normal prior from its middle to a bound. At 3, "
        "99.7 % of the law is inside the bounds.",
    )
    start: float | str | None = expert(
        None,
        description="First value tried by a local method.",
        unset="the middle of the bounds",
        examples=["1e-5 m/s"],
    )
    across: Literal["independent", "shared"] | None = user(
        None,
        description="On a table of sites, one value per site or one for all of them.",
        unset="one per site",
        examples=["shared"],
    )
    classes: str | None = user(
        None,
        description="Column of the sites whose classes have one value each.",
        unset="no class of sites",
        examples=["geology"],
    )
    along: str | None = user(
        None,
        description="Column of numbers of the sites the value follows in a straight line.",
        unset="no line",
        examples=["slope"],
    )


class PhaseOptions(Options):
    """[[calibration.phases]] one step: some parameters, on some targets, by one method.

    The values found are kept for the next phases, unless `keep_fixed` is false.
    """

    name: FolderName = Field(
        description="Name of the phase and of its folder.", examples=["transient"]
    )
    parameters: list[str] = Field(
        min_length=1, description="Parameters this phase looks for.", examples=[["K", "Sy"]]
    )
    targets: list[str] | dict[str, float] = Field(
        min_length=1,
        description="Targets this phase compares, as a list or as { name = weight }.",
        examples=[["streams"]],
    )
    method: str | dict[str, Any] | None = expert(
        None,
        description='A search method, or { name = "lhs_zoom", levels = [8, 6] } with its options.',
        unset="the method of [calibration]",
        examples=[{"name": "lhs_zoom", "levels": [8, 6]}],
    )
    max_trials: PositiveInt | Literal["auto"] | None = expert(
        None,
        description="Largest number of trials of this phase.",
        unset="max_trials of [calibration]",
        examples=[40],
    )
    starts: PositiveInt | None = expert(
        None,
        description="Number of times this phase plays its search, each from another start.",
        unset="starts of [calibration]",
        examples=[5],
    )
    bounds: dict[str, tuple[float | str, float | str]] = expert(
        default_factory=dict,
        description="Narrower bounds of some parameters for this phase only.",
        examples=[{"K": ["1e-6 m/s", "1e-4 m/s"]}],
    )
    regime: Literal["steady", "transient"] | None = user(
        None,
        description="Regime of the runs of this phase.",
        unset="the regime of [run]",
        examples=["steady"],
    )
    set: dict[str, Any] = expert(
        default_factory=dict,
        description='Keys of the project this phase changes: { "run.step" = "1 month" }.',
        examples=[{"run.step": "1 month"}],
    )
    period: Period | None = user(
        None,
        description="First and last day compared in this phase, both included.",
        unset="the days of the target, else of [calibration]",
        examples=[["2016-01-01", "2019-12-31"]],
    )
    check_period: Period | None = user(
        None,
        description="Days scored beside in this phase, which the search does not see.",
        unset="the days of the target, else of [calibration]",
        examples=[["2020-01-01", "2020-12-31"]],
    )
    after: str | None = expert(
        None,
        description="Phase that has to end by its own rule before this one starts.",
        unset="no condition",
        examples=["steady"],
    )
    keep_fixed: bool = expert(
        True, description="Give the values found by this phase to the next phases."
    )
    keep: Literal["best", "all", "none"] | PositiveInt | None = user(
        None,
        description="Trials of this phase kept as runs.",
        unset="keep of [calibration] for the last phase, none for the others",
        examples=["all"],
    )


# %% the [calibration] section
class CalibrationOptions(Options):
    """[calibration] the search of the parameters that make a model look like what was measured."""

    name: FolderName | None = user(
        None,
        description="Name of the session, a folder under sessions/.",
        unset="<run>_calibration",
        examples=["streams_then_heads"],
    )
    parameters: dict[FolderName, ParameterOptions] = Field(
        min_length=1,
        description="The unknowns of the search, one table for each.",
        examples=[{"K": {"bounds": ["1e-7 m/s", "1e-3 m/s"], "scale": "log"}}],
    )
    targets: dict[FolderName, Target] = Field(
        min_length=1,
        description="The measurements the model is compared with, one table for each.",
        examples=[{"streams": {"kind": "network", "observed": "data.hydrography"}}],
    )
    phases: list[PhaseOptions] = Field(
        default_factory=list, description="The steps of the search, in their order."
    )
    last_phase: FolderName | None = user(
        None,
        description="End after this phase. The ones before it are read back when they were played.",
        unset="every phase",
        examples=["conductivity"],
    )
    method: str | dict[str, Any] | None = expert(
        None,
        description="Search method, by name or as a table with its options.",
        unset="bisection for one parameter on distance_gap or mean_gap, else scipy_nelder_mead",
        examples=["cma_es"],
    )
    max_trials: PositiveInt | Literal["auto"] = expert(
        "auto",
        description="Largest number of trials. auto: what the method needs, else "
        "[calibration.stopping] open_budget.",
    )
    starts: PositiveInt = expert(
        1,
        description="Number of times the search is played, each from another start and with "
        "`max_trials` of its own. The best one is the answer, and the report says when another "
        "ended as good at other values. A phase whose method has no start plays once.",
        words="multistart restarts second local minimum equifinality",
        examples=[5],
    )
    seed: int = expert(0, ge=0, description="The same seed gives the same trials.")
    parallel: int = expert(
        1,
        ge=1,
        description="Trials played at once, each in its own process.",
        words="number of workers cores processes CPU",
    )
    period: Period | None = user(
        None,
        description="First and last day compared, both included.",
        unset="the whole run",
        examples=[["2016-01-01", "2019-12-31"]],
    )
    check_period: Period | None = user(
        None,
        description="Days scored beside, which the search does not see.",
        unset="no other days are scored",
        examples=[["2020-01-01", "2020-12-31"]],
    )
    keep: Literal["best", "all", "none"] | PositiveInt = user(
        "best", description="Trials kept as runs: the best one, this number of best ones, or all."
    )
    max_budget_error: float = expert(
        1.0,
        gt=0,
        unit="%",
        description="A trial whose water budget is off by more than this counts as failed.",
    )
    trial_limit: Duration | None = expert(
        None,
        gt=0,
        unit="s",
        description="Longest time one trial may take. It fails past it.",
        unset="no limit",
        examples=["10 min"],
    )
    weight: float = user(
        1.0,
        gt=0,
        unit="-",
        description="Share of a site in the cost, when sites share a parameter.",
    )
    uncertainty: bool = expert(
        True, description="One more solve per parameter at the end, for the width of each value."
    )
    fixed_range: dict[str, tuple[float | str, float | str]] = user(
        default_factory=dict,
        description='Plausible range of keys that are not fitted: { "model.Ss" = [1e-6, 1e-4] }. '
        "Two more solves each say how far the fitted values would move.",
        examples=[{"model.Ss": [1e-6, 1e-4]}],
    )
    stopping: StoppingNumbers = expert(
        StoppingNumbers(), description="When a search ends, beside the rule of its method."
    )
    widths: WidthNumbers = expert(
        WidthNumbers(), description="How the width of each fitted value is computed."
    )
    report: ReportNumbers = expert(
        ReportNumbers(), description="What a session says and keeps of its trials."
    )
    memory: MemoryNumbers = expert(
        MemoryNumbers(), description="What each process keeps between two trials."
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
        """Each phase has its own name, names what exists and comes after an earlier one, and
        with phases every parameter is looked for by one of them."""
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
        """The phases, or the single one that fits everything together.

        Returns
        -------
        list[PhaseOptions]
            The phases, else one phase named `all`.
        """
        if self.phases:
            return self.phases
        return [
            PhaseOptions(name="all", parameters=list(self.parameters), targets=list(self.targets))
        ]


def method_of(written: str | dict[str, Any] | None) -> tuple[str | None, dict[str, Any]]:
    """The name of a method and its options, from either way to write them.

    Parameters
    ----------
    written : str | dict[str, Any] | None
        Name of a method, or a table with `name` and its options, None for no method.

    Returns
    -------
    name : str | None
        Name of the method, None when none is written.
    options : dict[str, Any]
        Its options without the name.

    Raises
    ------
    ValueError
        When the table has no name.
    """
    if written is None or isinstance(written, str):
        return written, {}
    options = dict(written)
    if "name" not in options:
        raise ValueError(f"the method {written} has no name, write name = ...")
    return options.pop("name"), options
