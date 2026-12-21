"""Store refusals: a field or a table the registries do not hold is HMPY.E901."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from hydromodpy.errors import ResultsError, UnknownFieldError
from hydromodpy.runs.zarr_store import FolderStore
from hydromodpy.store import MemoryStore, check_field, check_table


def memory() -> MemoryStore:
    store = MemoryStore()
    store.write_time(np.array([1, 2]))
    return store


def folder(scratch) -> FolderStore:
    store = FolderStore(scratch, "s1", n_cells=2, n_layers=1)
    store.write_time(np.array([1, 2]))
    return store


@pytest.fixture(params=["memory", "folder"])
def store(request, scratch):
    return memory() if request.param == "memory" else folder(scratch)


def test_unknown_field_through_a_store(store):
    with pytest.raises(UnknownFieldError, match="HMPY.E901: Field 'heads' is not registered"):
        store.write_field("heads", np.zeros((2, 1, 2)))


def test_unknown_table_through_a_store(store):
    with pytest.raises(ResultsError, match="HMPY.E901: the table 'flows' is not in TABLES"):
        store.write_table("flows", pd.DataFrame({"a": [1]}))


def test_unknown_column_through_a_store(store):
    frame = pd.DataFrame({"timestep": [1], "flux": [2.0]})
    with pytest.raises(ResultsError, match=r"HMPY.E901: table budgets has no columns \['flux'\]"):
        store.write_table("budgets", frame)


def test_a_time_varying_field_needs_the_time_first(scratch):
    with pytest.raises(ValueError, match="write_time before the time-varying field head"):
        MemoryStore().write_field("head", np.zeros((2, 1, 2)))
    with pytest.raises(ValueError, match="write_time before the time-varying field head"):
        FolderStore(scratch, "s1", n_cells=2, n_layers=1).write_field("head", np.zeros((2, 1, 2)))


def test_the_refusal_is_the_error_of_errors_py():
    with pytest.raises(UnknownFieldError):
        check_field("heads")


def test_the_table_refusal_starts_with_the_code():
    with pytest.raises(ResultsError) as raised:
        check_table("flows", pd.DataFrame())
    assert str(raised.value).startswith("HMPY.E901: ")
