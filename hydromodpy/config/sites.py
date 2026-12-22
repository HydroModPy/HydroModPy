"""The `[sites]` section: many catchments played with one project.

The section says which table holds the sites, how its columns map to the keys of the project,
and which cases or sampled points are played on each of them. `campaign.run_project` plays it.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, field_validator, model_validator

from hydromodpy.options import Options


class CaseOptions(Options):
    """[sites.cases.<name>] what one case changes in the project: files, then values."""

    base: list[Path] = Field(
        default_factory=list,
        description="Project files laid over the project, in order.",
    )
    set: dict[str, Any] = Field(
        default_factory=dict,
        description="Dotted keys and their values, laid over the files.",
    )


class DesignParameter(Options):
    """[sites.design.parameters.<key>] the bounds of one sampled parameter, SI or texts with units."""

    bounds: tuple[Any, Any] = Field(
        description='The [low, high] of the parameter, SI numbers or texts with units: ["1e-6 m/s", "1e-3 m/s"].'
    )
    log: bool = Field(False, description="Sample in log, so the ratio of two points is even.")


class DesignOptions(Options):
    """[sites.design] sample points of the parameters instead of one fixed case; scipy.stats.qmc draws them."""

    n: int = Field(gt=0, description="Number of points drawn, one case per site per point.")
    method: Literal["lhs", "sobol", "halton", "random"] = Field(
        "lhs", description="The quasi-Monte Carlo engine of scipy.stats.qmc."
    )
    seed: int = Field(0, ge=0, description="Seed of the draw, the same seed gives the same points.")
    parameters: dict[str, DesignParameter] = Field(
        default_factory=dict,
        description="Dotted keys of the project file to sample, with their bounds.",
    )


class SitesOptions(Options):
    """[sites] many catchments played with one model: the table, the cases, the design, the machine."""

    shorthand = "table"

    table: Path = Field(description="The sites table, a .csv, .gpkg or .parquet file.")
    include: list[str] = Field(
        default_factory=list, description="Site names to play, all of the table when empty."
    )
    exclude: list[str] = Field(default_factory=list, description="Site names not to play.")
    bind: dict[str, str] = Field(
        default_factory=dict,
        description='Rename a column to a dotted key of the project file: { column = "model.K" }.',
    )
    cases: dict[str, CaseOptions] = Field(
        default_factory=dict,
        description="The cases of the campaign, one run `<site>-<case>` per site and case. "
        "Empty: the project is the only case.",
    )
    design: DesignOptions | None = Field(
        None,
        description="Sample points of the parameters, one run `<site>-d<k>` per site and point. "
        "Refused beside `cases`.",
    )
    parallel: int | None = Field(
        None, gt=0, description="Cases played at once, the CPUs of the machine when unset."
    )
    memory_per_case: float | None = Field(
        None,
        gt=0,
        description='Memory one case takes, "8 GB" or bytes. Unset: the largest peak of the cases '
        "that ended.",
    )

    @field_validator("memory_per_case", mode="before")
    @classmethod
    def _bytes(cls, value: Any) -> Any:
        """A memory with its unit, in bytes."""
        if not isinstance(value, str):
            return value
        match = re.fullmatch(r"\s*([0-9.]+)\s*([KMGT]?)B\s*", value, re.IGNORECASE)
        if match is None:
            raise ValueError(f'{value!r} is no memory, write "8 GB"')
        return float(match[1]) * 2 ** (10 * " KMGT".index(match[2].upper() or " "))

    @model_validator(mode="after")
    def _one_way_to_write_cases(self) -> SitesOptions:
        if self.cases and self.design is not None:
            raise ValueError("cases and design both write the cases, keep one of them")
        return self
