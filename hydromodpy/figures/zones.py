"""The zone a figure speaks of: the catchment of a run, or its whole domain.

The catchment is the cells that drain to the outlet, the ones the table `budgets` sums under
`catchment`, so a flow of that table divided by `zone_area` is a rate over the same ground. A run
without a delineated catchment (a synthetic site, a strip) is read over its active cells.
"""

from __future__ import annotations

from typing import Annotated, Literal

import numpy as np

from hydromodpy.runs.run import Run
from hydromodpy.runs.score import catchment_of

Zone = Annotated[
    Literal["catchment", "domain"],
    "the cells that drain to the outlet, or every active cell of the model",
]


def zone_of(run: Run, zone: str = "catchment") -> str:
    """The zone a run can give: the domain when it has no delineated catchment."""
    return "domain" if catchment_of(run.dataset()) is None else zone


def zone_cells(run: Run, zone: str = "catchment") -> np.ndarray:
    """The active cells of a zone, (cell,)."""
    active = (np.asarray(run.field("cell_activity").values) > 0).any(axis=0)
    basin = catchment_of(run.dataset()) if zone == "catchment" else None
    return active if basin is None else active & basin.reshape(-1)


def zone_area(run: Run, zone: str = "catchment") -> float:
    """The area of the cells of a zone, m2."""
    area = np.asarray(run.field("cell_area").values, dtype=float).reshape(-1)
    return float(area[zone_cells(run, zone)].sum())


def saturated_thickness(run: Run) -> np.ndarray:
    """The water column of each cell and layer at the last saved period, m, (layer, face); 0 where
    the cell is dry."""
    head = run.field("head").isel(time=-1).values
    head = np.where(np.isfinite(head), head, -np.inf)
    top = np.minimum(head, run.field("layer_top").values)
    return np.clip(top - run.field("layer_bottom").values, 0.0, None)
