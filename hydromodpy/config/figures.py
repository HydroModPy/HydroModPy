"""The `[figures]` section: what a run, a calibration or a campaign draws when it ends.

    [figures]
    on_error = "raise"

    [figures.draw.hydrograph]            # the figure of this name
    scale = "log"

    [figures.draw.depth_in_october]      # a name of your own, which is the name of the file
    figure = "map"
    variable = "water_table_depth"
    time = "2002-10-15"

The options of a figure are the arguments of its function in `hydromodpy.figures`.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import Field, model_validator

from hydromodpy.errors import HmpError
from hydromodpy.options import FolderName, Options


class FiguresOptions(Options):
    """[figures] what is drawn at the end of a run, a calibration or a campaign."""

    draw: dict[FolderName, dict[str, Any]] = Field(
        default_factory=dict,
        description="One table per file: `figure`, the name of the table when unset, and the "
        "arguments of this figure.",
    )
    formats: list[Literal["png", "svg", "pdf"]] = Field(
        default=["png"], min_length=1, description="Files written for each figure."
    )
    on_error: Literal["warn", "raise"] = Field(
        "warn",
        description="What a figure that cannot be drawn does. The run is complete in both cases.",
    )

    @model_validator(mode="after")
    def _known_figures_and_options(self) -> FiguresOptions:
        if self.draw:
            # matplotlib is read here only, so a project without figures opens faster
            from hydromodpy.figures.request import options_of

            for name, table in self.draw.items():
                options = {k: v for k, v in table.items() if k != "figure"}
                figure = table.get("figure", name)
                if not isinstance(figure, str):
                    raise ValueError(f"draw.{name}: figure = {figure!r} is not a name")
                try:
                    options_of(figure, options)
                except HmpError as error:
                    raise ValueError(f"draw.{name}: {error.message}") from None
        return self
