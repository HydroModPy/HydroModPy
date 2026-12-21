"""Refusals of [flow.sinks_sources.sfr] and of the stream build, one input per row.

Section rows raise pydantic ValidationError with the v2 message (model/sinks_sources/sfr.py
of the frozen tree). Build rows raise the target error with its code when the network is
resolved (solver/modflow6/builders/_sfr_network.py, _sfr_bed.py of the frozen tree).
"""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest
from pydantic import ValidationError
from shapely.geometry import LineString

from hydromodpy.errors import ConfigError, SolverError
from hydromodpy.grid import Grid
from hydromodpy.model.column import Column
from hydromodpy.model.streams import (
    ReachNetworkOptions,
    ReachOptions,
    bed_profile,
    number_reaches,
    resolve_network,
    terminal_reaches,
)
from hydromodpy.model.wells import WellLocation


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


def options(**kw) -> ReachNetworkOptions:
    return ReachNetworkOptions.model_validate({"enabled": True, **kw})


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


SECTION_ROWS = [
    pytest.param(
        {"runoff": {"kind": "constant", "value": -0.002}},
        "Stream network runoff = -0.002 is negative",
        id="negative_runoff",
    ),
    pytest.param(
        {"headwater_inflow": {"kind": "constant", "value": -1.0}},
        "Stream network headwater_inflow = -1 is negative",
        id="negative_inflow",
    ),
    pytest.param(
        {
            "evaporation": {
                "kind": "seasonal",
                "by_season": {"DJF": 1.0, "MAM": -2.0, "JJA": 1.0, "SON": 1.0},
            }
        },
        "Stream network evaporation = -2 is negative",
        id="negative_seasonal_evaporation",
    ),
    pytest.param(
        {"width": {"kind": "by_order", "widths": {}}},
        "needs at least one Strahler order",
        id="by_order_without_widths",
    ),
    pytest.param(
        {"outflow_to_lake": 1, "outflow_mvrtype": "FACTOR", "outflow_value": 2.0},
        r"outflow_value must be in \[0, 1\] for a FACTOR coupling",
        id="factor_outflow_above_one",
    ),
    pytest.param(
        {"streambed_k_unit": "m"},
        "is not a velocity unit",
        id="streambed_k_unit_not_a_velocity",
    ),
    pytest.param({"manning": 0.0}, "Input should be greater than 0", id="manning_zero"),
    pytest.param({"unknown_key": 1}, "Extra inputs are not permitted", id="unknown_key"),
]


@pytest.mark.parametrize(("body", "words"), SECTION_ROWS)
def test_the_sfr_section_refuses(body, words):
    with pytest.raises(ValidationError, match=words):
        options(**body)


BUILD_ROWS = [
    pytest.param(
        lambda: resolve_network(
            GRID, COLUMN, options(), [], name="net0", location="flow.sinks_sources.sfr.net0"
        ),
        ConfigError,
        "E101",
        "reach_trace holds no reach",
        id="empty_trace",
    ),
    pytest.param(
        lambda: resolve_network(
            GRID, COLUMN, options(), None, name="net0", location="flow.sinks_sources.sfr.net0"
        ),
        ConfigError,
        "E101",
        "has neither an explicit reaches table nor a bound reach_trace",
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
        "does not intersect any grid cell",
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
        "has a cycle",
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
        "lists reach 1 as a downstream connection",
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
        "is outside the network",
        id="connection_id_outside",
    ),
    pytest.param(
        lambda: resolve_network(
            GRID,
            COLUMN,
            options(
                reaches=[
                    {
                        "cell": {"kind": "absolute_xy", "x": 5.0, "y": 5.0},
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
        ConfigError,
        "E101",
        "supports the cell-based location",
        id="coordinate_location_on_an_explicit_reach",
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
                        "cell": {"kind": "cell", "cell": [0, 1, 0]},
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
        "is inactive",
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
                    {"length": 10.0, "width": 1.0, "slope": 0.01, "top": 98.0, "ustrf": 0.5},
                    {"length": 10.0, "width": 1.0, "slope": 0.01, "top": 97.0, "ustrf": 0.4},
                ]
            ),
            None,
            name="net0",
            location="flow.sinks_sources.sfr.net0",
        ),
        ConfigError,
        "E101",
        "must sum to 1.0",
        id="ustrf_siblings_do_not_sum_to_one",
    ),
    pytest.param(
        lambda: resolve_network(
            GRID,
            COLUMN,
            options(rectify_on_mesh=True),
            [parent(0, LineString([(0.0, 5.0), (10.0, 5.0)]))],
            name="net0",
            location="flow.sinks_sources.sfr.net0",
        ),
        ConfigError,
        "E101",
        "rectify_on_mesh is not built in this version",
        id="rectify_on_mesh",
    ),
    pytest.param(
        lambda: resolve_network(
            GRID,
            COLUMN,
            options(streambed_thickness=0.0),
            [parent(0, LineString([(0.0, 5.0), (10.0, 5.0)]))],
            name="net0",
            location="flow.sinks_sources.sfr.net0",
        ),
        ConfigError,
        "E101",
        "streambed_thickness must be > 0",
        id="zero_bed_thickness",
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
        ConfigError,
        "E101",
        "diversions requires the explicit reaches table",
        id="diversions_without_explicit_reaches",
    ),
]


@pytest.mark.parametrize(("call", "error", "code", "words"), BUILD_ROWS)
def test_the_stream_build_refuses(call, error, code, words):
    with pytest.raises(error, match=words) as exc:
        call()
    assert exc.value.code == code


def test_a_bed_that_cannot_fit_its_cell_is_refused():
    column = Column(
        ground=np.full(4, 100.0),
        top=np.full(4, 100.0),
        botm=np.full((1, 4), 99.9),  # 0.1 m thick: botm + rbth + 0.1 > top
        idomain=np.ones((1, 4), dtype=np.int64),
    )
    from hydromodpy.model.streams import freeze_network

    records = [
        {
            "ifno": 0,
            "cellid": (0, 0),
            "rlen": 10.0,
            "rwid": 1.0,
            "rgrd": 0.01,
            "rtp": 99.5,
            "upstream": (),
            "downstream": (),
            "ustrf": 1.0,
            "is_headwater": True,
            "is_terminal_to_lake": False,
            "terminal_lake": None,
        }
    ]
    net = freeze_network("net0", records, rbth=1.0, rhk=1e-6, man=0.035)
    with pytest.raises(SolverError, match="cannot hold a streambed") as exc:
        bed_profile(net, column, min_slope=1e-4, bed_incision=None, max_bed_sag=5.0, location="t")
    assert exc.value.code == "E405"


def test_several_outlets_without_a_terminal_flag_are_refused():
    from hydromodpy.model.streams import freeze_network

    records = [
        {
            "ifno": i,
            "cellid": (0, i),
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
        for i in range(2)
    ]
    net = freeze_network("net0", records, rbth=1.0, rhk=1e-6, man=0.035)
    with pytest.raises(ConfigError, match="has 2 network outlets"):
        terminal_reaches(net, location="flow.sinks_sources.sfr.net0")
