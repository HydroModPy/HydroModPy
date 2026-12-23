"""The `[figures]` section: what a run, a calibration or a campaign draws when it ends.

    [figures]
    report = true                        # also one HTML page with the main figures
    on_error = "raise"

    [figures.draw.hydrograph]            # the figure of this name
    scale = "log"

    [figures.draw.depth_in_october]      # a name of your own, which is the name of the file
    figure = "map"
    variable = "water_table_depth"
    time = "2002-10-15"

The options of a figure are the arguments of its function in `hydromodpy.figures`. The look they
share is `[figures.style]`, the class `Style` of `figure_style.py`:

    [figures.style]
    print_dpi = 600

    [figures.style.colours]
    simulated = "#AA3377"
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import Field, model_validator

from hydromodpy.errors import HmpError
from hydromodpy.figure_style import OverviewFigures, Style
from hydromodpy.options import FolderName, Options, expert


class FiguresOptions(Options):
    """[figures] what is drawn at the end of a run, a calibration or a campaign."""

    draw: dict[FolderName, dict[str, Any]] = Field(
        default_factory=dict,
        description="One table per file: `figure`, the name of the table when unset, and the "
        "arguments of this figure.",
        examples=[{"hydrograph": {"scale": "log"}}],
    )
    formats: list[Literal["png", "svg", "pdf"]] = Field(
        default=["png"], min_length=1, description="Files written for each figure."
    )
    report: bool = Field(
        default=False,
        description="Write `report.html` beside the figures at the end: one page with the main "
        "figures, the ones of `draw`, and the reason of each figure that is missing.",
    )
    on_error: Literal["warn", "raise"] = expert(
        "warn",
        description="What a figure that cannot be drawn does. The run is complete in both cases.",
    )
    style: Style = expert(Style(), description="The look shared by every figure.")
    overview: OverviewFigures = expert(
        OverviewFigures(), description="What the figures of the overview of a site show."
    )

    @model_validator(mode="after")
    def _known_figures_and_options(self) -> FiguresOptions:
        """Each table of draw names a figure there is and holds only options this figure takes."""
        if self.draw:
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
