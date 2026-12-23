"""The time series files of MODFLOW 6: the table of several series, and what it refuses."""

from __future__ import annotations

import pytest

from hydromodpy.errors import SolverError
from hydromodpy.solvers.modflow6.time_series import Ts6Series, attach_time_series, build_ts6_table


def series(name="s", times=(0.0, 1.0), values=(1.0, 2.0), interpolation="stepwise") -> Ts6Series:
    return Ts6Series(
        name=name, times=tuple(times), values=tuple(values), interpolation=interpolation
    )


def test_build_ts6_table_packs_series_sharing_one_axis():
    rows, names, methods = build_ts6_table(
        [series("a", (0.0, 10.0), (1.0, 2.0)), series("b", (0.0, 10.0), (3.0, 4.0), "linear")]
    )
    assert rows == [[0.0, 1.0, 3.0], [10.0, 2.0, 4.0]]
    assert names == ["a", "b"]
    assert methods == ["stepwise", "linear"]


# (series, ) -- one row per refusal, all E405.
TS6_REFUSALS = [
    [],
    [series("a"), series("a")],
    [series("a" * 17)],
    [series("")],
    [series(times=(1.0, 1.0))],
    [series(times=())],
    [series("a"), series("b", times=(0.0, 2.0))],
    [series("a", values=(1.0,))],
]


@pytest.mark.parametrize("series_list", TS6_REFUSALS)
def test_ts6_table_refusals(series_list):
    with pytest.raises(SolverError) as err:
        build_ts6_table(series_list)
    assert err.value.code == "E405"


def test_attach_time_series_refuses_a_package_without_ts():
    class NoTs:
        pass

    with pytest.raises(SolverError) as err:
        attach_time_series(NoTs(), [series()], filename="m.ts")
    assert err.value.code == "E405"
