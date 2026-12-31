"""The `[sites]` section: many catchments played with one project.

The section says which table holds the sites, or which gauges of Hub'Eau make it, how its columns map
to the keys of the project, and which cases or sampled points are played on each of them. Its windows score every run again,
on chosen days, in the table of the campaign. `campaign.run_project` plays it.
"""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BeforeValidator, Field, model_validator

from hydromodpy.options import FolderName, Options, expert, rises, user
from hydromodpy.runs.network_options import Area
from hydromodpy.scoring import METRICS


# %% cases and design
def as_bytes(value: Any) -> Any:
    """A memory in bytes, from a number or a text with its unit.

    Parameters
    ----------
    value : Any
        Memory as a number of bytes, or a text with its unit such as "8 GB".

    Returns
    -------
    Any
        Bytes as a float for a text, with 1 KB = 1024 B. Any other value is returned unchanged.

    Raises
    ------
    ValueError
        When the text is no memory.
    """
    if not isinstance(value, str):
        return value
    match = re.fullmatch(r"\s*([0-9.]+)\s*([KMGT]?)B\s*", value, re.IGNORECASE)
    if match is None:
        raise ValueError(f'{value!r} is no memory, write "8 GB"')
    return float(match[1]) * 2 ** (10 * " KMGT".index(match[2].upper() or " "))


Memory = Annotated[float, BeforeValidator(as_bytes, json_schema_input_type=float | str)]


class CaseOptions(Options):
    """[sites.cases.<name>] what one case changes in the project: files, then values."""

    base: list[Path] = Field(
        default_factory=list,
        description="Project files laid over the project, in order.",
        examples=[["wet.toml"]],
    )
    set: dict[str, Any] = Field(
        default_factory=dict,
        description="Dotted keys and their values, laid over the files.",
        examples=[{"model.K": "5e-5 m/s"}],
    )


class DesignParameter(Options):
    """[sites.design.parameters.<key>] the bounds of one sampled parameter, SI or texts with units."""

    bounds: tuple[Any, Any] = Field(
        description="The [low, high] of the parameter, SI numbers or texts with units.",
        examples=[["1e-6 m/s", "1e-3 m/s"]],
    )
    log: bool = Field(False, description="Sample in log, so the ratio of two points is even.")


class DesignOptions(Options):
    """[sites.design] sample points of the parameters instead of one fixed case; scipy.stats.qmc draws them."""

    n: int = Field(
        gt=0, description="Number of points drawn, one case per site per point.", examples=[20]
    )
    method: Literal["lhs", "sobol", "halton", "random"] = expert(
        "lhs", description="The quasi-Monte Carlo engine of scipy.stats.qmc."
    )
    seed: int = expert(
        0, ge=0, description="Seed of the draw, the same seed gives the same points."
    )
    parameters: dict[str, DesignParameter] = Field(
        default_factory=dict,
        description="Dotted keys of the project file to sample, with their bounds.",
        examples=[{"model.K": {"bounds": ["1e-6 m/s", "1e-3 m/s"], "log": True}}],
    )


# %% windows, jobs and gauges
class WindowOptions(Options):
    """[[sites.windows]] days on which every run of the campaign is scored again.

    Each run is compared with the records it holds, discharge, heads and lake levels, on these
    days only. The table of the campaign gets one column per window and metric,
    `discharge_nse_<window>`, with the station first when a run has several.
    """

    ties = (rises("start", "end", equal=True),)

    name: FolderName = Field(
        description="Name of the window, the end of the name of its columns.",
        examples=["dry-summers"],
    )
    start: date | None = user(
        None,
        description="First day of the window, included in the score.",
        unset="the start of each run",
        examples=["2016-01-01"],
    )
    end: date | None = user(
        None,
        description="Last day of the window, included in the score.",
        unset="the end of each run",
        examples=["2018-12-31"],
    )
    months: list[Annotated[int, Field(ge=1, le=12)]] | None = user(
        None,
        min_length=1,
        description="Calendar months whose days are scored, 1 to 12. A step of a flow counts "
        "when all its days are in them.",
        unset="every month",
        examples=[[6, 7, 8, 9]],
    )
    metrics: list[str] = user(
        ["nse"],
        min_length=1,
        description="Metrics of a series scored on the window, one column each.",
        examples=[["nse", "kge"]],
    )

    @model_validator(mode="after")
    def _metrics_of_a_series(self) -> WindowOptions:
        """A window scores metrics of a series, not of a stream network."""
        names = ", ".join(name for name, row in METRICS.items() if not row.network)
        for metric in self.metrics:
            if metric not in METRICS or METRICS[metric].network:
                raise ValueError(f"no metric {metric!r} for a series, use {names}")
        return self


class SlurmOptions(Options):
    """[sites.slurm] what each task of the job array asks of the cluster, see `hmp run --slurm`."""

    partition: str | None = expert(
        None,
        description="Partition of the cluster.",
        unset="the one of the cluster",
        examples=["normal"],
    )
    time: str = expert("01:00:00", description="Longest time of one case, as Slurm reads it.")
    cpus: int = expert(1, ge=1, description="Processors of one case.")
    memory: str = expert("4 GB", description="Memory of one case.")


class HubeauOptions(Options):
    """[sites.hubeau] the gauges of Hub'Eau that make the table, when its file is not there yet.

    The file is then the truth: it is read as it is, you may edit it, and deleting it asks the
    service again.
    """

    ties = (
        rises("start", "end"),
        rises("smallest_area", "largest_area"),
    )

    bbox: tuple[float, float, float, float] = Field(
        description="Rectangle [xmin, ymin, xmax, ymax] the gauges lie in, in `crs`.",
        examples=[[300_000.0, 6_750_000.0, 400_000.0, 6_850_000.0]],
    )
    crs: str | None = user(
        None,
        unset="site.crs",
        description="CRS of the rectangle.",
        examples=["EPSG:2154"],
    )
    min_years: float | None = user(
        None,
        gt=0,
        unit="years",
        unset="any gauge",
        description="Fewest years a gauge was open. Hub'Eau gives the days it opened and closed, "
        "not the gaps of its record.",
        examples=[15],
    )
    start: date | None = user(
        None,
        unset="the opening of each gauge",
        description="First day of the years that count, such as the start of the calibration.",
        examples=["2000-01-01"],
    )
    end: date | None = user(
        None,
        unset="today",
        description="Last day of the years that count.",
        examples=["2020-12-31"],
    )
    smallest_area: Area | None = user(
        None,
        gt=0,
        unit="m2",
        unset="no bound",
        description="Smallest catchment, by the area Hub'Eau publishes. A gauge without a published "
        "area is left out once an area is bounded.",
        examples=["10 km2"],
    )
    largest_area: Area | None = user(
        None,
        gt=0,
        unit="m2",
        unset="no bound",
        description="Largest catchment, by the same area.",
        examples=["500 km2"],
    )

    @model_validator(mode="after")
    def _box_has_an_area(self) -> HubeauOptions:
        """The rectangle goes from its low corner to its high one."""
        xmin, ymin, xmax, ymax = self.bbox
        if not (xmin < xmax and ymin < ymax):
            raise ValueError(f"bbox needs xmin < xmax and ymin < ymax, got {list(self.bbox)}")
        return self


# %% the [sites] section
class SitesOptions(Options):
    """[sites] many catchments played with one model: the table, the cases, the design, the machine."""

    shorthand = "table"
    choices = ({"cases": (), "design": ()},)

    table: Path = Field(
        description="The sites table, a .csv, .gpkg or .parquet file.", examples=["sites.csv"]
    )
    hubeau: HubeauOptions | None = user(
        None,
        unset="the table is yours",
        description="Gauges of Hub'Eau that make the table when its file is not there yet, one "
        "site per gauge.",
        examples=[{"bbox": [300_000.0, 6_750_000.0, 400_000.0, 6_850_000.0], "min_years": 15}],
    )
    include: list[str] = Field(
        default_factory=list,
        description="Site names to play, all of the table when empty.",
        examples=[["nancon", "canut"]],
    )
    exclude: list[str] = Field(
        default_factory=list,
        description="Site names of the table that are not played.",
        examples=[["meu"]],
    )
    bind: dict[str, str] = Field(
        default_factory=dict,
        description='Rename a column to a dotted key of the project file: { column = "model.K" }.',
        examples=[{"conductivity": "model.K"}],
    )
    cases: dict[str, CaseOptions] = Field(
        default_factory=dict,
        description="The cases of the campaign, one run `<site>-<case>` per site and case. "
        "Empty: the project is the only case.",
        examples=[{"wet": {"set": {"model.recharge": "1 mm/day"}}}],
    )
    design: DesignOptions | None = user(
        None,
        description="Sample points of the parameters, one run `<site>-d<k>` per site and point.",
        unset="no sampling",
        examples=[{"n": 20, "parameters": {"model.K": {"bounds": ["1e-6 m/s", "1e-3 m/s"]}}}],
    )
    windows: list[WindowOptions] = Field(
        default_factory=list,
        description="Windows every run is scored on again, into columns of the table of the "
        "campaign. Adding one solves nothing again.",
        examples=[[{"name": "dry-summers", "months": [6, 7, 8, 9], "metrics": ["nse"]}]],
    )
    parallel: int | None = expert(
        None,
        gt=0,
        description="Cases played at once, each in its own process.",
        unset="the CPUs of the machine",
        examples=[4],
    )
    slurm: SlurmOptions = expert(
        default_factory=SlurmOptions, description="What one case asks of a Slurm cluster."
    )
    memory_per_case: Memory | None = expert(
        None,
        gt=0,
        unit="byte",
        description='Memory one case takes, "8 GB" or bytes. It bounds how many cases run at once.',
        unset="the largest peak of the cases that ended",
        examples=["8 GB"],
    )

    @model_validator(mode="after")
    def _one_window_per_name(self) -> SitesOptions:
        """Each window of [sites] has its own name, which names its columns."""
        names = [window.name for window in self.windows]
        twice = sorted({name for name in names if names.count(name) > 1})
        if twice:
            raise ValueError(f"two windows are named {twice[0]}, rename one")
        return self
