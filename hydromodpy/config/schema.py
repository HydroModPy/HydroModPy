"""The TOML schema of a project: one section per options class, nothing defined here.

`ProjectConfig` gathers the options classes of the library under the keys of the v2, so a
v2 project file loads unchanged. A section a later lot owns (`display`, `observation`,
`transport`, `workflow`, `export`) is kept as given and not read yet.
"""

from __future__ import annotations

from functools import cache
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, create_model

from hydromodpy.data.recharge import RechargeData
from hydromodpy.mesh import MeshOptions
from hydromodpy.model import DomainOptions, FlowOptions
from hydromodpy.runs.record import ResultsOptions
from hydromodpy.solvers import ProcessOptions, solver_section
from hydromodpy.terrain.site import GeographicOptions
from hydromodpy.time import TimeOptions


class SiteOptions(BaseModel):
    """[site] the name of the site the project models."""

    model_config = ConfigDict(extra="forbid")
    name: str | None = None


class DataOptions(BaseModel):
    """[data] the data sources of the run."""

    model_config = ConfigDict(extra="forbid")
    types: list[str] = Field(default_factory=list, description="Kinds of data the run loads.")
    inference_mode: Literal["warn", "strict"] = Field(
        "warn", description="What a data type the run needs but does not list does."
    )
    oceanic: dict = Field(default_factory=dict, description="Sea level sources (later lot).")
    recharge: RechargeData = Field(default_factory=RechargeData)


class SimulationOptions(BaseModel):
    """[simulation] the name of the run, its window and its processes."""

    model_config = ConfigDict(extra="forbid")
    name: str = Field(
        "run",
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$",
        description="Name of the run and of its folder under runs/, letters, digits, _ . -.",
    )
    description: str = ""
    time: TimeOptions | None = None
    process: list[ProcessOptions] = Field(default_factory=lambda: [ProcessOptions()])
    results: ResultsOptions = Field(default_factory=ResultsOptions)


@cache
def project_class() -> type[BaseModel]:
    """The class of a whole project file. Built once, since [solver] reads SOLVERS."""
    raw = (dict, Field(default_factory=dict, description="Read by a later lot."))
    return create_model(
        "ProjectConfig",
        __config__=ConfigDict(extra="forbid"),
        __doc__="A whole project file.",
        export=(list, Field(default_factory=list, description="Read by a later lot.")),
        workflow=raw,
        site=(SiteOptions, Field(default_factory=SiteOptions)),
        geographic=(GeographicOptions, Field(default_factory=GeographicOptions)),
        domain=(DomainOptions, Field(default_factory=DomainOptions)),
        data=(DataOptions, Field(default_factory=DataOptions)),
        flow=(FlowOptions, Field(default_factory=FlowOptions)),
        transport=raw,
        simulation=(SimulationOptions, Field(default_factory=SimulationOptions)),
        solver=(solver_section(), Field(default_factory=solver_section())),
        mesh=(MeshOptions, Field(default_factory=MeshOptions)),
        display=raw,
        observation=raw,
    )


def json_schema() -> dict:
    """The JSON schema of a project file."""
    return project_class().model_json_schema()
