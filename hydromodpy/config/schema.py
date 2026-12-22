"""The TOML schema of a project: one section per options class, nothing defined here.

`ProjectConfig` gathers the options classes of the library under the section keys of
the project file. A section the run does not read yet (`display`, `observation`,
`workflow`, `export`) is kept as given.
"""

from __future__ import annotations

from functools import cache
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, create_model

from hydromodpy.data import SECTIONS
from hydromodpy.data.climate import VolumeClosureOptions
from hydromodpy.mesh import MeshOptions
from hydromodpy.model import DomainOptions, FlowOptions
from hydromodpy.model.estimates import RechargeEstimatesOptions
from hydromodpy.model.initial import SpinupOptions
from hydromodpy.runs.record import ResultsOptions
from hydromodpy.solvers import ProcessOptions, solver_section, transport_section
from hydromodpy.terrain.site import GeographicOptions
from hydromodpy.time import TimeOptions


class SiteOptions(BaseModel):
    """[site] the name of the site the project models."""

    model_config = ConfigDict(extra="forbid")
    name: str | None = None


@cache
def data_class() -> type[BaseModel]:
    """[data]: the kinds of data a run loads, then one optional section per kind of `SECTIONS`."""
    sections = {
        name: (cls | None, Field(None, description=(cls.__doc__ or "").split("\n")[0]))
        for name, cls in SECTIONS.items()
    }
    return create_model(
        "DataOptions",
        __config__=ConfigDict(extra="forbid"),
        __doc__="[data] the data sources of the run.",
        types=(list[str], Field(default_factory=list, description="Kinds of data the run loads.")),
        inference_mode=(
            Literal["warn", "strict"],
            Field(
                "warn",
                description="A data type the run needs but does not declare: warn and go on, or refuse.",
            ),
        ),
        volume_closure=(VolumeClosureOptions | None, Field(None)),
        **sections,
    )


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
    """The class of a whole project file. Built once, since [solver] and [transport] read the solvers."""
    raw = (dict, Field(default_factory=dict, description="Kept as given, not read yet."))
    return create_model(
        "ProjectConfig",
        __config__=ConfigDict(extra="forbid"),
        __doc__="A whole project file.",
        export=(list, Field(default_factory=list, description="Kept as given, not read yet.")),
        workflow=raw,
        site=(SiteOptions, Field(default_factory=SiteOptions)),
        geographic=(GeographicOptions, Field(description="The site of the model.")),
        domain=(DomainOptions, Field(default_factory=DomainOptions)),
        data=(data_class(), Field(default_factory=data_class())),
        flow=(FlowOptions, Field(default_factory=FlowOptions)),
        recharge_estimates=(RechargeEstimatesOptions | None, Field(None)),
        transport=(transport_section(), Field(default_factory=transport_section())),
        simulation=(SimulationOptions, Field(default_factory=SimulationOptions)),
        solver=(solver_section(), Field(default_factory=solver_section())),
        mesh=(MeshOptions, Field(default_factory=MeshOptions)),
        display=raw,
        observation=raw,
        spinup=(
            SpinupOptions | None,
            Field(None, description="[spinup] the cyclic spin-up loop of the project."),
        ),
    )


def json_schema() -> dict:
    """The JSON schema of a project file."""
    return project_class().model_json_schema()
