"""Refusals of [model.streams.<name>] and of the stream build, one input per row.

Each row gives the exception class, the code when the build raises it itself, and one word
naming the option at fault. Section rows raise pydantic ValidationError (the loader turns
them into ConfigError E101, so no code on the row). Build rows raise ConfigError or
SolverError with their code when the network is resolved.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from pydantic import ValidationError
from shapely.geometry import LineString

from hydromodpy.errors import ConfigError, SolverError
from hydromodpy.grid import Grid
from hydromodpy.model.column import Column
from hydromodpy.model.streams import (
    bed_profile,
    diversion_records,
    feeding_reaches,
    freeze_network,
    number_reaches,
    resolve_network,
)
from hydromodpy.model.streams_options import ReachNetworkOptions
from hydromodpy.time import TimeAxis


def quad_grid(nrow: int = 2, ncol: int = 2, dx: float = 10.0) -> Grid:
    verts = np.array(
        [[i * dx, (nrow - j) * dx] for j in range(nrow + 1) for i in range(ncol + 1)], dtype=float
    )

    def v(i: int, j: int) -> int:
        return j * (ncol + 1) + i

    cells = np.array(
        [
            [v(i, j), v(i + 1, j), v(i + 1, j + 1), v(i, j + 1)]
            for j in range(nrow)
            for i in range(ncol)
        ],
        dtype=np.int64,
    )
    return Grid(
        vertices=verts,
        cells=cells,
        centres=verts[cells].mean(axis=1),
        engine="regular",
        shape=(nrow, ncol),
    )


GRID = quad_grid()
COLUMN = Column(
    ground=np.full(4, 100.0),
    top=np.full(4, 100.0),
    botm=np.full((1, 4), 90.0),
    idomain=np.ones((1, 4), dtype=np.int64),
)


_AXIS = TimeAxis(
    start=np.datetime64("2003-01-01T00:00:00", "s"),
    ends=np.array(["2003-01-02"], dtype="datetime64[s]"),
    steady=np.array([False]),
    nstp=np.ones(1, dtype=np.int64),
    tsmult=np.ones(1),
)


def options(**kw) -> ReachNetworkOptions:
    return ReachNetworkOptions.model_validate(kw)


def parent(ifno: int, line, rtp: float = 99.0, rgrd: float = 0.01, upstream=(), downstream=()):
    return SimpleNamespace(
        ifno=ifno,
        line=line,
        rtp=rtp,
        rgrd=rgrd,
        strahler=1,
        area_km2=1.0,
        upstream=tuple(upstream),
        downstream=tuple(downstream),
        is_terminal_to_lake=False,
        terminal_lake=None,
    )


_REACH = {"length": 10.0, "width": 1.0, "slope": 0.01, "top": 99.0}

SECTION_ROWS = [
    pytest.param({"runoff": -0.002}, "values must be >= 0", id="negative_runoff"),
    pytest.param({"headwater_inflow": "-1 m3/s"}, "values must be >= 0", id="negative_inflow"),
    pytest.param(
        {
            "evaporation": {
                "by_season": {"winter": 1.0, "spring": -2.0, "summer": 1.0, "autumn": 1.0},
                "unit": "mm/day",
            }
        },
        "values must be >= 0",
        id="negative_seasonal_evaporation",
    ),
    pytest.param({"rainfall": 1.0}, "write the unit", id="rain_without_a_unit"),
    pytest.param({"width": {"by_order": {}}}, "by_order", id="by_order_without_widths"),
    pytest.param({"width": {"by_order": {0: 1.0}}}, "by_order", id="order_zero"),
    pytest.param({"width": {"value": 1.0, "coef": 2.0}}, "say the same thing", id="two_widths"),
    pytest.param({"width": {"exp": 0.5}}, "needs value or by_order or coef", id="no_width"),
    pytest.param({"width": {"value": 1.0, "exp": 0.5}}, "exp", id="exp_alone"),
    pytest.param({"bed_incision": -0.1}, "greater than or equal to 0", id="bed_above_the_ground"),
    pytest.param({"bed_incision": {}}, "needs value or by_order", id="no_depth"),
    pytest.param(
        {"bed_incision": {"value": 0.5, "by_order": {1: 0.3}}},
        "say the same thing",
        id="two_depths",
    ),
    pytest.param(
        {"bed_incision": 0.5, "reaches": [{**_REACH}]},
        "does not go with reaches",
        id="depth_and_top",
    ),
    pytest.param(
        {"outflow_to_lake": "a", "outflow_value": 2.0},
        "share in [0, 1]",
        id="factor_outflow_above_one",
    ),
    pytest.param(
        {"outflow_to_lake": "a", "outflow_rule": "upto", "outflow_value": "1 m"},
        "not discharge",
        id="outflow_value_not_a_discharge",
    ),
    pytest.param({"bed_K": "1 m"}, "not velocity", id="bed_k_not_a_velocity"),
    pytest.param({"bed_thickness": 0.0}, "bed_thickness", id="zero_bed_thickness"),
    pytest.param({"manning": 0.0}, "manning", id="manning_zero"),
    pytest.param(
        {"reaches": [{**_REACH, "cell": {"x": 5.0, "y": 5.0}}]},
        "cell",
        id="coordinate_location_on_an_explicit_reach",
    ),
    pytest.param(
        {"reaches": [{**_REACH, "layer": 0}]}, "layer needs cell", id="layer_without_cell"
    ),
    pytest.param(
        {"diversions": [{"reach": 1, "to_reach": 2, "value": "0.5 m3/s"}]},
        "not fraction",
        id="share_with_a_unit",
    ),
    pytest.param({"unknown_key": 1}, "unknown_key", id="unknown_key"),
]


@pytest.mark.parametrize(("body", "word"), SECTION_ROWS)
def test_the_sfr_section_refuses(body, word):
    with pytest.raises(ValidationError) as raised:
        options(**body)
    assert word in str(raised.value)


BUILD_ROWS = [
    pytest.param(
        lambda: resolve_network(
            GRID, COLUMN, options(), [], name="net0", location="flow.sinks_sources.sfr.net0"
        ),
        ConfigError,
        "E101",
        "reach_trace",
        id="empty_trace",
    ),
    pytest.param(
        lambda: resolve_network(
            GRID, COLUMN, options(), None, name="net0", location="flow.sinks_sources.sfr.net0"
        ),
        ConfigError,
        "E101",
        "reach_trace",
        id="no_trace_no_reaches",
    ),
    pytest.param(
        lambda: resolve_network(
            GRID,
            COLUMN,
            options(),
            [parent(0, LineString([(500.0, 500.0), (600.0, 600.0)]))],
            name="net0",
            location="flow.sinks_sources.sfr.net0",
        ),
        ConfigError,
        "E101",
        "polyline",
        id="line_off_the_mesh",
    ),
    pytest.param(
        lambda: number_reaches(
            [{"cellid": (0, 0)}, {"cellid": (0, 1)}],
            [(0, 1), (1, 0)],
            location="flow.sinks_sources.sfr.net0",
        ),
        ConfigError,
        "E101",
        "cycle",
        id="cycle",
    ),
    pytest.param(
        lambda: resolve_network(
            GRID,
            COLUMN,
            options(
                reaches=[
                    {"length": 10.0, "width": 1.0, "slope": 0.01, "top": 99.0, "downstream": [1]},
                    {"length": 10.0, "width": 1.0, "slope": 0.01, "top": 98.0},
                ]
            ),
            None,
            name="net0",
            location="flow.sinks_sources.sfr.net0",
        ),
        ConfigError,
        "E101",
        "downstream",
        id="downstream_to_the_first_reach",
    ),
    pytest.param(
        lambda: resolve_network(
            GRID,
            COLUMN,
            options(
                reaches=[
                    {"length": 10.0, "width": 1.0, "slope": 0.01, "top": 99.0, "upstream": [7]}
                ]
            ),
            None,
            name="net0",
            location="flow.sinks_sources.sfr.net0",
        ),
        ConfigError,
        "E101",
        "upstream",
        id="connection_id_outside",
    ),
    pytest.param(
        lambda: resolve_network(
            GRID,
            Column(
                ground=np.full(4, 100.0),
                top=np.full(4, 100.0),
                botm=np.full((1, 4), 90.0),
                idomain=np.array([[1, 1, 0, 0]], dtype=np.int64),
            ),
            options(
                reaches=[
                    {
                        "cell": [1, 0],
                        "length": 10.0,
                        "width": 1.0,
                        "slope": 0.01,
                        "top": 99.0,
                    }
                ]
            ),
            None,
            name="net0",
            location="flow.sinks_sources.sfr.net0",
        ),
        SolverError,
        "E405",
        "inactive",
        id="explicit_reach_on_an_inactive_cell",
    ),
    pytest.param(
        lambda: resolve_network(
            GRID,
            COLUMN,
            options(
                reaches=[
                    {
                        "length": 10.0,
                        "width": 1.0,
                        "slope": 0.01,
                        "top": 99.0,
                        "downstream": [2, 3],
                    },
                    {
                        "length": 10.0,
                        "width": 1.0,
                        "slope": 0.01,
                        "top": 98.0,
                        "upstream_fraction": 0.5,
                    },
                    {
                        "length": 10.0,
                        "width": 1.0,
                        "slope": 0.01,
                        "top": 97.0,
                        "upstream_fraction": 0.4,
                    },
                ]
            ),
            None,
            name="net0",
            location="flow.sinks_sources.sfr.net0",
        ),
        ConfigError,
        "E101",
        "ustrf",
        id="ustrf_siblings_do_not_sum_to_one",
    ),
    pytest.param(
        lambda: resolve_network(
            GRID,
            COLUMN,
            options(diversions=[{"reach": 1, "to_reach": 2}]),
            [parent(0, LineString([(0.0, 5.0), (10.0, 5.0)]))],
            name="net0",
            location="flow.sinks_sources.sfr.net0",
        ),
        ValidationError,
        None,
        "diversions needs reaches",
        id="diversions_without_explicit_reaches",
    ),
]


def _traced(**kw):
    return resolve_network(
        GRID,
        COLUMN,
        options(rectify_on_mesh=True, **kw),
        [parent(0, LineString([(0.0, 5.0), (10.0, 5.0)]))],
        name="net0",
        location="flow.sinks_sources.sfr.net0",
    )


def _diverted(to_reach: int = 2, rule: str = "fraction", value=0.5, reaches=None):
    split = options(
        reaches=reaches or [{**_REACH, "downstream": [2]}, {**_REACH, "upstream": [1]}],
        diversions=[{"reach": 1, "to_reach": to_reach, "rule": rule, "value": value}],
    )
    net = resolve_network(GRID, COLUMN, split, name="net0", location="t")
    return diversion_records(split, net, _AXIS, Path("."), location="t")


BUILD_ROWS += [
    pytest.param(lambda: _traced(), ConfigError, "E101", "descent", id="rectify_without_descent"),
    pytest.param(
        lambda: _traced(connected_to_aquifer=False),
        ValidationError,
        None,
        "rectify_on_mesh needs connected_to_aquifer",
        id="rectify_off_the_aquifer",
    ),
    pytest.param(
        lambda: _traced(reaches=[_REACH]),
        ValidationError,
        None,
        "rectify_on_mesh does not go with reaches",
        id="rectify_of_a_reach_table",
    ),
    pytest.param(
        lambda: _diverted(to_reach=3), ConfigError, "E101", "outside", id="diversion_outside"
    ),
    pytest.param(
        lambda: _diverted(to_reach=1),
        ConfigError,
        "E101",
        "downstream",
        id="diversion_not_downstream",
    ),
    pytest.param(lambda: _diverted(value=1.5), ConfigError, "E101", "share", id="share_above_one"),
    pytest.param(
        lambda: _diverted(rule="upto", value=-1.0),
        ConfigError,
        "E101",
        "0 or more",
        id="negative_diversion",
    ),
]


@pytest.mark.parametrize(("call", "error", "code", "word"), BUILD_ROWS)
def test_the_stream_build_refuses(call, error, code, word):
    with pytest.raises(error) as exc:
        call()
    assert getattr(exc.value, "code", None) == code
    assert word in str(exc.value)


def _record(ifno, cell):
    return {
        "ifno": ifno,
        "cellid": (0, cell),
        "rlen": 10.0,
        "rwid": 1.0,
        "rgrd": 0.01,
        "rtp": 99.0,
        "upstream": (),
        "downstream": (),
        "ustrf": 1.0,
        "is_headwater": True,
        "is_terminal_to_lake": False,
        "terminal_lake": None,
    }


def test_a_bed_that_cannot_fit_its_cell_is_refused():
    column = Column(
        ground=np.full(4, 100.0),
        top=np.full(4, 100.0),
        botm=np.full((1, 4), 99.9),  # 0.1 m thick: botm + rbth + 0.1 > top
        idomain=np.ones((1, 4), dtype=np.int64),
    )
    net = freeze_network("net0", [_record(0, 0)], ReachNetworkOptions())
    with pytest.raises(SolverError) as exc:
        bed_profile(
            net,
            column,
            min_slope=1e-4,
            bed_incision=0.0,
            max_bed_sag=5.0,
            bed_clearance=0.1,
            location="t",
        )
    assert exc.value.code == "E405"
    assert "is 0.10 m thick there, and the bed asks for 1.10 m" in str(exc.value)


def test_several_outlets_without_a_terminal_flag_are_refused():
    none = np.zeros(2, dtype=bool)
    with pytest.raises(ConfigError) as exc:
        feeding_reaches(none, none, location="model.streams.net0")
    assert exc.value.code == "E101"
    assert "outlets" in str(exc.value)
