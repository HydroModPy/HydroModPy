"""K17, X03: the Call holds what bounds or observes a run, never a science value."""

from __future__ import annotations

import dataclasses

import pytest

from hydromodpy.call import Bounds, Call, Clock

# Every field of Call with its type. A new field is a decision: it lands here first.
FIELDS = {
    "root": "Path",
    "data_root": "Path",
    "bounds": "Bounds",
    "lock": "Path | None",
    "stop_flag": "Path | None",
    "clock": "Clock",
    "pulse": "Callable[[], None] | None",
    "deadline": "float | None",
    "work": "Path | None",
    "listeners": "tuple[Listener, ...]",
    "network": "Any",  # [data.network] of the project, a way to download, never a science value
}


def test_the_call_has_its_fields_and_no_more():
    found = {f.name: f.type for f in dataclasses.fields(Call)}
    assert found == FIELDS


def test_the_call_is_frozen(scratch):
    call = Call.local(scratch)
    with pytest.raises(dataclasses.FrozenInstanceError):
        call.root = scratch / "other"  # type: ignore[misc]


def test_no_field_holds_a_science_value():
    for f in dataclasses.fields(Call):
        assert not any(word in f.type for word in ("ndarray", "dict", "Model")), f.name
    # the only number the Call may hold is its deadline, a bound: the monotonic instant
    # at which the seconds of the bounds are used up, never a value of the aquifer
    numbers = [
        f.name for f in dataclasses.fields(Call) if any(w in f.type for w in ("float", "int"))
    ]
    assert numbers == ["deadline"]


def test_bounds_and_clock_are_their_own_types(scratch):
    call = Call.bounded(scratch, seconds=5.0)
    assert isinstance(call.bounds, Bounds) and isinstance(call.clock, Clock)
    assert call.bounds.seconds == 5.0
