"""Refusals of [flow.sinks_sources.lakes.<id>], one input per row.

Section rows raise pydantic ValidationError with the v2 message (model/sinks_sources/lake.py,
flow_barrier.py). Build rows raise ConfigError E101 when the Model is built (builders
lake_cells.py, lake_bed_regrid.py, lake_bed_abacus.py, lake_column_regrade.py of the v2).
"""

from __future__ import annotations

import numpy as np
import pytest
from pydantic import ValidationError
from shapely.geometry import LineString, box

from hydromodpy.errors import ConfigError
from hydromodpy.grid import Grid
from hydromodpy.model.column import Column
from hydromodpy.model.lake_bed import carve_lake_bed, reconcile_bed_to_abacus, regrade_column_to_bed
from hydromodpy.model.lake_cells import apply_lake_mask, lake_cells_of_lakes
from hydromodpy.model.lakes import LakeOptions
from hydromodpy.terrain.dem import Raster

BASE = {"enabled": True, "bedleak": 1e-6, "initial_stage": 10.0}


def quads(nrow=3, ncol=3, dx=10.0, dy=10.0) -> Grid:
    nodes = [(i * dx, (nrow - j) * dy) for j in range(nrow + 1) for i in range(ncol + 1)]
    cells = []
    for r in range(nrow):
        for c in range(ncol):
            nw = r * (ncol + 1) + c
            cells.append([nw, nw + 1, nw + ncol + 2, nw + ncol + 1])
    vertices, cells = np.array(nodes, dtype=float), np.array(cells, dtype=np.int64)
    return Grid(
        vertices=vertices,
        cells=cells,
        centres=vertices[cells].mean(axis=1),
        engine="regular",
        shape=(nrow, ncol),
        crs="EPSG:2154",
    )


def column_of(grid: Grid, idomain=None) -> Column:
    n = grid.n_cells
    return Column(
        ground=np.full(n, 5.0),
        top=np.full(n, 5.0),
        botm=np.stack([np.full(n, -5.0), np.full(n, -10.0)]),
        idomain=np.ones((2, n), dtype=np.int32) if idomain is None else idomain,
    )


@pytest.mark.parametrize(
    ("body", "words"),
    [
        ({**BASE, "unknown_key": 1}, "Extra inputs are not permitted"),
        ({"enabled": True, "initial_stage": 10.0}, "bedleak"),
        ({**BASE, "bedleak": -1e-6}, "bedleak"),
        ({**BASE, "bedleak_unit": "m"}, "not inverse_time"),
        ({**BASE, "initial_stage": "high"}, "not a number with an optional unit"),
        ({**BASE, "occupied_layers": 0}, "occupied_layers"),
        (
            {**BASE, "outlets": [{"kind": "SPECIFIED", "lakeout": 0}]},
            "requires either rate or forcing",
        ),
        (
            {
                **BASE,
                "outlets": [
                    {
                        "kind": "SPECIFIED",
                        "rate": 1.0,
                        "forcing": {"kind": "constant", "value": 1.0},
                    }
                ],
            },
            "rate and forcing are mutually exclusive",
        ),
        (
            {**BASE, "outlets": [{"kind": "WEIR", "invert": 12.0, "lakeout": 0}]},
            "outlet WEIR takes exactly",
        ),
        (
            {
                **BASE,
                "outlets": [
                    {"kind": "MANNING", "invert": 12.0, "width": 2.0, "rough": 0.03, "lakeout": 0}
                ],
            },
            "outlet MANNING takes exactly",
        ),
        (
            {
                **BASE,
                "outlets": [
                    {
                        "kind": "WEIR",
                        "invert": 12.0,
                        "width": 2.0,
                        "lakeout": 1,
                        "mover": {"lake": 2},
                    }
                ],
            },
            "sets both lakeout and mover",
        ),
        (
            {
                **BASE,
                "outlets": [
                    {"kind": "WEIR", "invert": 12.0, "width": 2.0, "mover": {"lake": 1, "reach": 2}}
                ],
            },
            "needs exactly one of lake, reach",
        ),
        (
            {
                **BASE,
                "outlets": [
                    {
                        "kind": "WEIR",
                        "invert": 12.0,
                        "width": 2.0,
                        "mover": {"lake": 1, "value": 2.0},
                    }
                ],
            },
            r"must be in \[0, 1\] for a FACTOR",
        ),
        (
            {**BASE, "bed_reconstruction": {"enabled": True, "exposed_band_runoff": True}},
            "exposed_band_runoff requires dynamic_area",
        ),
        (
            {**BASE, "rainfall": {"kind": "constant", "value": -1.0}},
            "Lake rainfall = -1 is negative",
        ),
        (
            {
                **BASE,
                "withdrawal": {
                    "kind": "seasonal",
                    "by_month": {
                        1: 1.0,
                        2: -2.0,
                        3: 1.0,
                        4: 1.0,
                        5: 1.0,
                        6: 1.0,
                        7: 1.0,
                        8: 1.0,
                        9: 1.0,
                        10: 1.0,
                        11: 1.0,
                        12: 1.0,
                    },
                },
            },
            "Lake withdrawal = -2 is negative",
        ),
        (
            {**BASE, "rainfall": {"kind": "constant", "value": 1.0, "units": "m3/s"}},
            "a discharge unit, not velocity",
        ),
        (
            {
                **BASE,
                "cutoff_wall": {
                    "enabled": True,
                    "line": [[0.0, 0.0]],
                    "depths": [2.0],
                    "hydchr": 1e-12,
                },
            },
            "line needs at least two vertices",
        ),
        (
            {
                **BASE,
                "cutoff_wall": {
                    "enabled": True,
                    "line": [[0.0, 0.0], [1.0, 1.0]],
                    "depths": [2.0],
                    "base_elevation": 1.0,
                    "hydchr": 1e-12,
                },
            },
            "needs exactly one vertical extent",
        ),
        (
            {
                **BASE,
                "cutoff_wall": {
                    "enabled": True,
                    "line": [[0.0, 0.0], [1.0, 1.0]],
                    "line_path": "wall.csv",
                    "depths": [2.0],
                    "hydchr": 1e-12,
                },
            },
            "needs exactly one geometry source",
        ),
        (
            {
                **BASE,
                "cutoff_wall": {
                    "enabled": True,
                    "auto": True,
                    "line": [[0.0, 0.0], [1.0, 1.0]],
                    "depths": [2.0],
                    "hydchr": 1e-12,
                },
            },
            "auto derives the trace",
        ),
        (
            {
                **BASE,
                "cutoff_wall": {
                    "enabled": True,
                    "line": [[0.0, 0.0], [1.0, 1.0]],
                    "depths": [2.0],
                    "hydchr": 1e-12,
                    "k": 1e-12,
                },
            },
            "resistance is over-specified",
        ),
        (
            {
                **BASE,
                "cutoff_wall": {
                    "enabled": True,
                    "line": [[0.0, 0.0], [1.0, 1.0]],
                    "depths": [2.0],
                    "k": 1e-12,
                },
            },
            "needs a resistance source",
        ),
        (
            {
                **BASE,
                "cutoff_wall": {
                    "enabled": True,
                    "line": [[0.0, 0.0], [1.0, 1.0]],
                    "depths": [-2.0],
                    "hydchr": 1e-12,
                },
            },
            "depths must be positive",
        ),
        (
            {
                **BASE,
                "cutoff_wall": {
                    "enabled": True,
                    "line": [[0.0, 0.0], [1.0, 1.0]],
                    "depths": [2.0],
                    "hydchr": 1e-12,
                    "hydchr_unit": "m/s",
                },
            },
            "not inverse_time",
        ),
    ],
)
def test_the_lake_section_refuses(body, words):
    with pytest.raises(ValidationError, match=words):
        LakeOptions.model_validate(body)


@pytest.mark.parametrize(
    ("call", "words"),
    [
        (
            lambda grid: lake_cells_of_lakes(
                grid, column_of(grid), {"lac": box(100, 100, 120, 120)}
            ),
            "polygon does not intersect any grid cell",
        ),
        (
            lambda grid: apply_lake_mask(column_of(grid), {"lac": [99]}, occupied_layers=1),
            "cell 99 is outside the grid",
        ),
        (
            lambda grid: apply_lake_mask(column_of(grid), {"lac": [0]}, occupied_layers=0),
            "occupied_layers must be >= 1",
        ),
        (
            lambda grid: apply_lake_mask(column_of(grid), {"lac": [0]}, occupied_layers=2),
            "must leave at least one active layer below the lake",
        ),
        (
            lambda grid: apply_lake_mask(
                column_of(
                    grid,
                    np.array(
                        [[1, 1, 1, 1, 1, 1, 1, 1, 1], [-1, 1, 1, 1, 1, 1, 1, 1, 1]], dtype=np.int32
                    ),
                ),
                {"lac": [0]},
                occupied_layers=1,
            ),
            "no active cell under the lake",
        ),
        (
            lambda grid: lake_cells_of_lakes(
                grid,
                column_of(grid),
                {"a": box(0, 0, 20, 20), "b": box(0, 0, 20, 20)},
            ),
            "lost every grid cell",
        ),
        (
            lambda grid: lake_cells_of_lakes(
                grid,
                column_of(grid),
                {"lac": box(0, 20, 30, 30)},
                wall_lines={"lac": LineString([(30.0, 20.0), (0.0, 20.0)])},
            ),
            "classifies every cell as downstream",
        ),
    ],
)
def test_the_lake_cells_refuse_at_build(call, words):
    grid = quads()
    with pytest.raises(ConfigError, match=words) as caught:
        call(grid)
    assert caught.value.code == "E101"


def _raster() -> Raster:
    return Raster(
        np.array([[1.0, 2.0], [3.0, 4.0]]), (10.0, 0.0, 0.0, 0.0, -10.0, 20.0), None, None
    )


def _carve_options(**extra) -> LakeOptions:
    return LakeOptions.model_validate({**BASE, "bed_reconstruction": {"enabled": True, **extra}})


def test_a_carve_without_bathymetry_is_refused():
    grid = quads()
    with pytest.raises(ConfigError, match="no lake_bathymetry raster was loaded") as caught:
        carve_lake_bed(
            column_of(grid),
            grid,
            {"lac": [0]},
            {"lac": {0: 100.0}},
            {"lac": _carve_options()},
            bathymetry={},
            abacus={},
        )
    assert caught.value.code == "E101"


def test_a_reconcile_without_abacus_is_refused():
    grid = quads()
    with pytest.raises(
        ConfigError, match="reconcile_to_abacus is on but no abacus was loaded"
    ) as caught:
        carve_lake_bed(
            column_of(grid),
            grid,
            {"lac": [0]},
            {"lac": {0: 100.0}},
            {"lac": _carve_options()},
            bathymetry={"lac": _raster()},
            abacus={},
        )
    assert caught.value.code == "E101"


def test_a_column_too_thin_for_the_carve_is_refused():
    with pytest.raises(ConfigError, match="column too thin") as caught:
        regrade_column_to_bed(
            top=0.0,
            botm_col=np.array([-0.1, -0.2]),
            bed=-0.15,
            occupied_layers=1,
            min_thickness=0.5,
        )
    assert caught.value.code == "E101"


def test_an_abacus_that_does_not_rise_is_refused():
    with pytest.raises(ConfigError, match="abacus stage must be strictly increasing") as caught:
        reconcile_bed_to_abacus(
            bed_by_cell={0: 1.0},
            area_by_cell={0: 100.0},
            abacus_stage=[1.0, 1.0],
            abacus_sarea=[10.0, 20.0],
        )
    assert caught.value.code == "E101"
