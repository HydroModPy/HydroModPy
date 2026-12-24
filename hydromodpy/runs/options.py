"""[run]: what is played, the name of a run, its time, and what its folder keeps."""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import Field, field_validator

from hydromodpy.model.initial import SpinupOptions
from hydromodpy.options import FolderName, Options, expert, needs, user
from hydromodpy.store import StorageOptions
from hydromodpy.time import TimeOptions, parse_step
from hydromodpy.units import Length

Mode = Literal["simulation", "calibration", "prepare", "spinup"]
"""What `hmp run` does with a project file."""


class PointOptions(Options):
    """[run.points.<name>] a place where the head of the aquifer is followed."""

    choices = ({"layer": (), "depth": ()},)

    at: tuple[Length, Length] = Field(
        description="Easting and northing of the point, in the CRS of the site.",
        examples=[[350_250, 6_790_400]],
    )
    layer: int | None = user(
        None,
        ge=0,
        unset="the first active layer",
        description="Layer the head is read in, 0 at the top.",
        examples=[0],
    )
    depth: Length | None = user(
        None,
        ge=0,
        unset="the first active layer",
        description="Depth under the ground the head is read at, in place of a layer.",
        examples=["12 m"],
    )


class RunOptions(TimeOptions):
    """[run] what is played, the name of the run, its time, and what its folder keeps."""

    ties = (
        needs("until", ("mode", "prepare")),
        needs("refused_data", ("mode", "prepare"), ("until", "data")),
    )

    name: FolderName = Field(
        "run",
        description="Name of the run and of its folder under `runs/`: letters, digits, `_ . -`. "
        "A run with the same name is kept, the new one ends with `_v2`.",
    )
    mode: Mode = Field(
        "simulation",
        description="What `hmp run` does with this file. `simulation` solves the model once. "
        "`calibration` fits the parameters of [calibration]. `prepare` solves nothing and keeps what "
        "the steps up to `until` make, a catchment cut out of a DEM for instance. `spinup` plays the "
        "run again until its first head settles, as [run.spinup] says. With a [sites] table, the first "
        "three do it on every site. A file that holds [calibration] writes its mode.",
        examples=["calibration"],
        words="workflow what to do simulate calibrate prepare command",
    )
    until: Literal["site", "data", "mesh", "model"] = user(
        "data",
        description="Last step of the mode `prepare`. `site` cuts the catchment out of the DEM, "
        "`data` also loads the records and the maps, `mesh` also makes the cells, `model` also "
        "builds what the solver reads. The run keeps what these steps made, and [[export]] writes "
        "it. Up to `data`, no key of [model] is needed.",
        words="catchment only delineate watershed prepare cut without solve",
    )
    refused_data: Literal["warn", "raise"] = expert(
        "warn",
        description="What a source of [data] that does not answer does when the run stops at `data`. "
        "`warn` keeps the others, and the answer of `hmp run` says why each kind is `missing`. "
        "`raise` stops the run. A run that goes further always stops.",
    )
    precision: Literal["compact", "exact"] = Field(
        "compact",
        description="How the fields are stored. `compact` rounds them to about 5 digits, which "
        "divides their size by three or more, `exact` keeps the 16 digits of the solver.",
    )
    keep_solver_files: bool = Field(
        False,
        description="Keep the input and output files of the solver under `solver/`, to open them "
        "in another program. They are often larger than the results.",
    )
    fields: list[str] | None = user(
        None,
        unset="every field",
        description="Fields the solver stores beside the head. Fewer fields make a smaller run.",
        examples=[["water_table_depth", "seepage"]],
    )
    chunk: str | None = user(
        None,
        unset="one window",
        description="Length of the windows a long transient run is cut in. Each window is a run of "
        "its own, which starts from the last state of the one before.",
        examples=["1 year"],
    )
    points: dict[str, PointOptions] = Field(
        default_factory=dict,
        description="Places where the head is followed, one table per point under its name.",
    )
    spinup: SpinupOptions | None = user(
        None,
        unset="no loop",
        description="Play the run again from its own end until the first head settles.",
        words="warm up equilibrium start",
    )
    budget_warning: float = expert(
        1.0,
        gt=0,
        unit="%",
        description="A run whose water budget is off by more says it beside its label. 1 % is the "
        "usual limit of a groundwater model.",
    )
    storage: StorageOptions = expert(
        default_factory=StorageOptions, description="How the results take their place on disk."
    )

    @property
    def last_step(self) -> str | None:
        """The step a run stops after without a solve, None for a run that is solved."""
        return self.until if self.mode == "prepare" else None

    @field_validator("mode", mode="before")
    @classmethod
    def _no_overview(cls, value: Any) -> Any:
        """The page of a site is the report of a prepared run."""
        if value == "overview":
            raise ValueError(
                'write mode = "prepare", and report = true in [figures] for the page of the site'
            )
        return value

    @field_validator("name")
    @classmethod
    def _no_version(cls, value: str) -> str:
        """A name does not end like the version of a run, `_v2`."""
        if re.search(r"_v\d+$", value):
            raise ValueError(f"{value} ends like the version of a run, which is given by itself")
        return value

    @field_validator("chunk")
    @classmethod
    def _a_length_of_time(cls, value: str | None) -> str | None:
        """A window is a number of days, months or years."""
        if value is not None:
            parse_step(value)
        return value
