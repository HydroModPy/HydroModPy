"""[run]: the name of a run, its time, and what its folder keeps."""

from __future__ import annotations

import re
from typing import Literal

from pydantic import Field, field_validator, model_validator

from hydromodpy.model.initial import SpinupOptions
from hydromodpy.options import FolderName, Options
from hydromodpy.time import TimeOptions, parse_step
from hydromodpy.units import Length


class PointOptions(Options):
    """[run.points.<name>] a place where the head of the aquifer is followed."""

    at: tuple[Length, Length] = Field(description="Easting and northing, m.")
    layer: int | None = Field(
        None, ge=0, description="Layer, 0 at the top, the first active one when unset."
    )
    depth: Length | None = Field(None, ge=0, description="Depth under the top, m, in place of it.")

    @model_validator(mode="after")
    def _one_height(self) -> PointOptions:
        if self.layer is not None and self.depth is not None:
            raise ValueError("a point has a layer or a depth, remove one")
        return self


class RunOptions(TimeOptions):
    """[run] the name of the run, its time, and what its folder keeps."""

    name: FolderName = Field(
        "run",
        description="Name of the run and of its folder under runs/, letters, digits, _ . -.",
    )
    precision: Literal["compact", "exact"] = Field(
        "compact", description="Fields in float32 at 16 bits of mantissa, or in float64."
    )
    keep_solver_files: bool = Field(
        False, description="Keep the files of the solver under solver/."
    )
    fields: list[str] | None = Field(
        None, description="Fields the solver stores beside the head, all of them when unset."
    )
    chunk: str | None = Field(
        None, description='Length of the windows a long run is cut in, "1 year".'
    )
    points: dict[str, PointOptions] = Field(default_factory=dict, description="Heads to follow.")
    spinup: SpinupOptions | None = Field(None, description="Loop that settles the first head.")

    @field_validator("name")
    @classmethod
    def _no_version(cls, value: str) -> str:
        if re.search(r"_v\d+$", value):
            raise ValueError(f"{value} ends like the version of a run, which is given by itself")
        return value

    @field_validator("chunk")
    @classmethod
    def _a_length_of_time(cls, value: str | None) -> str | None:
        if value is not None:
            parse_step(value)
        return value
