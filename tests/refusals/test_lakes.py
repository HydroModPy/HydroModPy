"""Refusals of [model.lakes.<name>], one input per row.

Section rows raise pydantic ValidationError at load time; build rows raise ConfigError
E101 (or SolverError E405) when the Model is built.
"""

from __future__ import annotations

import re
from types import SimpleNamespace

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
from hydromodpy.model.streams import refuse_unknown_lake_names
from hydromodpy.model.streams_options import ReachNetworkOptions
from hydromodpy.terrain.dem import Raster

BASE = {"bed_leakance": 1e-6, "initial_stage": 10.0}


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


def _weir(**kw) -> dict:
    return {"type": "weir", "crest": 12.0, "width": 2.0, **kw}


def _wall(**kw) -> dict:
    return {"line": [[0.0, 0.0], [1.0, 1.0]], "depth": 2.0, "leakance": 1e-12, **kw}


def _gate(**kw) -> dict:
    return {"type": "gate", "law": {"coefficient": 2.0, "origin": 10.0}, **kw}


MANNING = {"type": "manning", "invert": 12.0, "width": 2.0, "manning": 0.03, "slope": 0.001}

# (section body, message fragment) -- refused at load time by pydantic.
SECTION_ROWS = [
    ({**BASE, "unknown_key": 1}, "Extra inputs are not permitted"),
    ({**BASE, "enabled": True}, "Extra inputs are not permitted"),
    ({"initial_stage": 10.0}, "bed_leakance"),
    ({**BASE, "bed_leakance": -1e-6}, "bed_leakance"),
    ({**BASE, "bed_leakance": "1 m"}, "not inverse_time"),
    ({**BASE, "initial_stage": "high"}, "not a number with an optional unit"),
    ({**BASE, "occupied_layers": 0}, "occupied_layers"),
    ({**BASE, "bed": False}, "valid dictionary"),
    (
        {**BASE, "bed": {"exposed_band_runoff": True}},
        "exposed_band_runoff needs dynamic_area",
    ),
    ({**BASE, "outlets": _weir()}, "valid list"),
    ({**BASE, "outlets": [{"crest": 12.0, "width": 2.0}]}, "discriminator 'type'"),
    ({**BASE, "outlets": [{"type": "weir", "crest": 12.0}]}, "width"),
    ({**BASE, "outlets": [_weir(slope=0.01)]}, "Extra inputs are not permitted"),
    ({**BASE, "outlets": [{**MANNING, "slope": None}]}, "slope"),
    ({**BASE, "outlets": [{"type": "specified"}]}, "rate"),
    ({**BASE, "outlets": [{"type": "specified", "rate": "1 m"}]}, "not discharge"),
    ({**BASE, "outlets": [_weir(drowned=True)]}, "drowned needs to"),
    ({**BASE, "outlets": [_gate(law=None)]}, "needs law or curve"),
    ({**BASE, "outlets": [_gate(curve=[[10.0, 0.0], [11.0, 1.0]])]}, "law and curve say the same"),
    ({**BASE, "outlets": [_gate(minimum=0.1)]}, "minimum needs target"),
    ({**BASE, "outlets": [_gate(response=3)]}, "response needs target"),
    ({**BASE, "outlets": [_gate(target="1 m3/s")]}, "not length"),
    (
        {**BASE, "outlets": [_gate(law=None, curve=[[11.0, 0.0], [10.0, 1.0]])]},
        "write the pairs by rising stage",
    ),
    (
        {**BASE, "outlets": [_gate(law=None, curve=[[10.0, 1.0], [11.0, 0.5]])]},
        "a discharge that does not go down",
    ),
    ({**BASE, "outlets": [_weir(to="b", mover={"lake": "c"})]}, "to and mover say the same"),
    ({**BASE, "outlets": [_weir(mover={})]}, "needs lake or reach or downstream_reach"),
    ({**BASE, "outlets": [_weir(mover={"lake": "b", "reach": 2})]}, "lake and reach say"),
    (
        {**BASE, "outlets": [_weir(mover={"lake": "b", "discharge_at": [1.0, 2.0]})]},
        "discharge_at goes with downstream_reach",
    ),
    ({**BASE, "outlets": [_weir(mover={"lake": "b", "value": 2.0})]}, "share in [0, 1]"),
    (
        {**BASE, "outlets": [_weir(mover={"lake": "b", "rule": "upto", "value": -1.0})]},
        "0 or more",
    ),
    ({**BASE, "rainfall": 1.0}, "write the unit of the numbers"),
    ({**BASE, "rainfall": "-1 mm/day"}, "values must be >= 0"),
    ({**BASE, "rainfall": {"value": 1.0, "unit": "m3/s"}}, "not velocity"),
    ({**BASE, "withdrawal": {"by_month": [1.0, -2.0] + [1.0] * 10}}, "values must be >= 0"),
    ({**BASE, "cutoff_wall": _wall(line=[[0.0, 0.0]])}, "at least two [x, y] points"),
    ({**BASE, "cutoff_wall": _wall(line=None)}, "needs line or auto"),
    ({**BASE, "cutoff_wall": _wall(dam_axis={"setback": 30.0})}, "dam_axis needs auto"),
    ({**BASE, "cutoff_wall": _wall(auto=True)}, "line and auto say the same thing"),
    ({**BASE, "cutoff_wall": _wall(base=1.0)}, "depth and base say the same thing"),
    ({**BASE, "cutoff_wall": _wall(K=1e-12)}, "leakance and K say the same thing"),
    (
        {**BASE, "cutoff_wall": _wall(leakance=None, K=1e-12)},
        "K needs thickness",
    ),
    ({**BASE, "cutoff_wall": _wall(depth=-2.0)}, "write it positive"),
    ({**BASE, "cutoff_wall": _wall(leakance="1 m/s")}, "not inverse_time"),
]


@pytest.mark.parametrize(("body", "fragment"), SECTION_ROWS)
def test_the_lake_section_refuses(body, fragment):
    with pytest.raises(ValidationError, match=re.escape(fragment)):
        LakeOptions.model_validate(body)


# (build call, message fragment) -- refused at build time, ConfigError E101.
BUILD_ROWS = [
    (
        lambda grid: lake_cells_of_lakes(grid, column_of(grid), {"lac": box(100, 100, 120, 120)}),
        "does not intersect any grid cell",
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
                np.array([[1] * 9, [-1] + [1] * 8], dtype=np.int32),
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
]


@pytest.mark.parametrize(("call", "fragment"), BUILD_ROWS)
def test_the_lake_cells_refuse_at_build(call, fragment):
    grid = quads()
    with pytest.raises(
        ConfigError, match=fragment.replace("(", "\\(").replace(")", "\\)")
    ) as caught:
        call(grid)
    assert caught.value.code == "E101"


def _raster() -> Raster:
    return Raster(
        np.array([[1.0, 2.0], [3.0, 4.0]]), (10.0, 0.0, 0.0, 0.0, -10.0, 20.0), None, None
    )


def _carve_options(**extra) -> LakeOptions:
    return LakeOptions.model_validate({**BASE, "bed": extra or True})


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


# (outlets of lake "a", outflow_to_lake of network "n", message fragment)
NAME_ROWS = [
    ([_weir(to="c")], None, "outlets[0].to = 'c' names no lake (known: a, b)"),
    ([_weir(mover={"lake": "c"})], None, "outlets[0].mover.lake = 'c' names no lake"),
    ([_weir(), _weir(to="a")], None, "outlets[1].to = 'a' sends the lake into itself"),
    ([], "c", "model.streams.n.outflow_to_lake = 'c' names no lake (known: a, b)"),
]


@pytest.mark.parametrize(("outlets", "fed", "fragment"), NAME_ROWS)
def test_a_lake_name_that_does_not_exist_is_refused(outlets, fed, fragment):
    model = SimpleNamespace(
        lakes={
            "a": LakeOptions.model_validate({**BASE, "outlets": outlets}),
            "b": LakeOptions.model_validate(BASE),
        },
        streams={"n": ReachNetworkOptions(outflow_to_lake=fed)},
    )
    assert fragment in refuse_unknown_lake_names(model)


def test_known_lake_names_pass():
    model = SimpleNamespace(
        lakes={
            "a": LakeOptions.model_validate({**BASE, "outlets": [_weir(to="b")]}),
            "b": LakeOptions.model_validate(BASE),
        },
        streams={"n": ReachNetworkOptions(outflow_to_lake="a")},
    )
    assert refuse_unknown_lake_names(model) is None
