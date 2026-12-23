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
    """The zone a run can give: the domain when it has no delineated catchment.

    Parameters
    ----------
    run : Run
        Run whose catchment is looked up.
    zone : str, optional
        Zone asked for, "catchment" or "domain".

    Returns
    -------
    str
        "domain" when the run has no delineated catchment, else `zone`.
    """
    return "domain" if catchment_of(run.dataset()) is None else zone


def zone_cells(run: Run, zone: str = "catchment") -> np.ndarray:
    """The active cells of a zone, (cell,).

    Parameters
    ----------
    run : Run
        Run whose active cells are read.
    zone : str, optional
        "catchment" for the cells that drain to the outlet, "domain" for every active cell.

    Returns
    -------
    np.ndarray
        Mask of the cells of the zone, (cell,).
    """
    active = (np.asarray(run.field("cell_activity").values) > 0).any(axis=0)
    basin = catchment_of(run.dataset()) if zone == "catchment" else None
    return active if basin is None else active & basin.reshape(-1)


def zone_area(run: Run, zone: str = "catchment") -> float:
    """The area of the cells of a zone, m2.

    Parameters
    ----------
    run : Run
        Run whose cell areas are read.
    zone : str, optional
        "catchment" for the cells that drain to the outlet, "domain" for every active cell. From
        `figures.budget.water_budget_table`.

    Returns
    -------
    float
        Area of the zone, in m2.
    """
    area = np.asarray(run.field("cell_area").values, dtype=float).reshape(-1)
    return float(area[zone_cells(run, zone)].sum())


def saturated_thickness(run: Run) -> np.ndarray:
    """Compute the water column of each cell and layer at the last saved period.

    Parameters
    ----------
    run : Run
        Run whose heads and layer elevations are read.

    Returns
    -------
    np.ndarray
        Saturated thickness in m, (layer, face), 0 where the cell is dry.
    """
    head = run.field("head").isel(time=-1).values
    head = np.where(np.isfinite(head), head, -np.inf)
    top = np.minimum(head, run.field("layer_top").values)
    return np.clip(top - run.field("layer_bottom").values, 0.0, None)
