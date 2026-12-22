"""The models of the validation cases: one layer in SI units, its periods and its fixed heads."""

from __future__ import annotations

import numpy as np

from hydromodpy.grid import Grid
from hydromodpy.model import Model
from hydromodpy.model.boundaries import FixedHead
from hydromodpy.model.column import Column
from hydromodpy.model.initial import HeadRule
from hydromodpy.time import TimeAxis


def one_layer_model(
    grid: Grid,
    *,
    ground: np.ndarray | float,
    bottom: np.ndarray | float,
    K: np.ndarray | float,
    time: TimeAxis,
    initial: HeadRule,
    Sy: np.ndarray | float = 0.1,
    Ss: float = 1e-10,
    recharge: np.ndarray | float = 0.0,
    boundaries: tuple = (),
    **fields,
) -> Model:
    """A Model of one layer from `ground` down to `bottom` [m], K [m/s], Ss [1/m], recharge [m/s].

    A property is one value or one per cell; the recharge is one value, or `(nper, n)`. Ss is
    almost zero by default, so the storage of the water table alone acts, as the exact
    solutions assume. `fields` are other fields of the `Model` (`wells`, `K22`, `angles`).
    """
    n = grid.n_cells
    nper = time.ends.size

    def per_cell(value) -> np.ndarray:
        return np.broadcast_to(np.asarray(value, dtype=float), (n,)).copy()

    column = Column(
        ground=per_cell(ground),
        top=per_cell(ground),
        botm=per_cell(bottom)[None, :],
        idomain=np.ones((1, n), dtype=np.int32),
    )
    return Model(
        grid=grid,
        column=column,
        ground=per_cell(ground),
        K=per_cell(K)[None, :],
        Sy=per_cell(Sy)[None, :],
        Ss=per_cell(Ss)[None, :],
        time=time,
        recharge=np.broadcast_to(np.asarray(recharge, dtype=float), (nper, n)).copy(),
        initial=initial,
        boundaries=boundaries,
        **{"K33": None, **fields},
    )


START = np.datetime64("2003-01-01T00:00:00", "s")
"""The date the periods of a case count from. No exact solution depends on it."""


def steady_time(days: float = 1.0) -> TimeAxis:
    """One steady period of `days` days."""
    return TimeAxis(
        start=START,
        ends=np.array([START + np.timedelta64(round(days * 86400), "s")]),
        steady=np.array([True]),
        nstp=np.ones(1, dtype=np.int64),
        tsmult=np.ones(1),
    )


def stepped_time(period_s: float, nper: int, nstp: int = 1) -> TimeAxis:
    """`nper` transient periods of `period_s` seconds, each cut in `nstp` equal steps."""
    ends = START + (np.arange(1, nper + 1) * round(period_s)).astype("timedelta64[s]")
    return TimeAxis(
        start=START,
        ends=ends,
        steady=np.zeros(nper, dtype=bool),
        nstp=np.full(nper, nstp, dtype=np.int64),
        tsmult=np.ones(nper),
    )


def fixed_head(side: str, cells: np.ndarray, head: float | np.ndarray, nper: int = 1) -> FixedHead:
    """A head [m] held on cells of the first layer: one value, or `(nper, cells)`."""
    cells = np.asarray(cells, dtype=np.int64)
    return FixedHead(
        name=side,
        where=side,
        layers=np.zeros(cells.size, dtype=np.int64),
        cells=cells,
        head=np.broadcast_to(np.asarray(head, dtype=float), (nper, cells.size)).copy(),
    )
