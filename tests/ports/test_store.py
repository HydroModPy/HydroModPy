"""Port Store: MemoryStore and the folder store get the same writes and read back the same."""

from __future__ import annotations

import logging
import os
import signal
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from pydantic import BaseModel, ValidationError

from hydromodpy.errors import ResultsError, UnknownFieldError
from hydromodpy.runs.zarr_store import FolderStore, Study
from hydromodpy.store import MemoryStore, Store

STORE_METHODS = ("write_time", "write_field", "write_array", "write_state", "write_table")


def _process_state() -> dict[str, object]:
    """What rule 15 forbids a store write to alter in its process."""
    return {
        "cwd": str(Path.cwd()),
        "environ": dict(os.environ),
        "signals": {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)},
        "root_handlers": list(logging.root.handlers),
    }


N_CELLS = 3
TIME = np.array([86400, 172800, 259200], dtype=np.int64)
# 130.5 and 131.25 are exact at 16 kept bits; 130.123456789 rounds to 130 + 63/512.
HEAD = np.array(
    [
        [[130.5, 131.25, 130.123456789]],
        [[130.5, 1e30, 131.25]],  # 1e30 is a solver no-data and reads back NaN
        [[129.0, 129.5, 130.0]],
    ]
)
DRAIN = -np.array([[[0.0, 0.5, 0.25]], [[0.0, 0.5, 0.25]], [[1.0, 2.0, 4.0]]])
STATE = np.array([[1.5, 2.5, 3.5]])
INTERFACES = np.array([[10.0, 11.0, 12.0], [0.0, 1.0, 2.0]])
BUDGETS = pd.DataFrame(
    {
        "timestep": [0, 1],
        "zone_id": ["catchment", "catchment"],
        "term": ["budget_recharge", "budget_drain"],
        "flux_in": [2.0, 0.0],
        "flux_out": [0.0, 1.5],
        "unit": ["m3 s-1", "m3 s-1"],
    }
)

EXPECTED_HEAD = np.array(
    [
        [[130.5, 131.25, 130.123046875]],
        [[130.5, np.nan, 131.25]],
        [[129.0, 129.5, 130.0]],
    ],
    dtype=np.float32,
)


def write(store) -> None:
    """The writes of one small run, in the order a solver makes them."""
    store.write_time(TIME)
    store.write_field("head", HEAD[:2], start=0)
    store.write_field("head", HEAD[2:], start=2)
    store.write_field("budget_drain", DRAIN)
    store.write_array("interfaces", INTERFACES, ("level", "cell"), {"units": "m"})
    store.write_state("head_last", STATE)
    store.write_table("budgets", BUDGETS)


def read_memory(store: MemoryStore) -> dict:
    return {
        "time": store.time,
        "head": store.fields["head"],
        "budget_drain": store.fields["budget_drain"],
        "interfaces": store.fields["interfaces"],
        "state": store.state["head_last"],
        "budgets": store.tables["budgets"].drop(columns="run_id"),
    }


def read_folder(scratch) -> dict:
    import zarr

    fields = zarr.open_group(str(scratch / "fields.zarr"), mode="r")
    state = zarr.open_group(str(scratch / "final_state.zarr"), mode="r")
    frame = pd.read_parquet(scratch / "tables" / "budgets.parquet")
    return {
        "time": fields["time"][...],
        "head": fields["head"][...],
        "budget_drain": fields["budget_drain"][...],
        "interfaces": fields["interfaces"][...],
        "state": state["head_last"][...],
        "budgets": frame.drop(columns="run_id"),
    }


@pytest.fixture(params=["memory", "folder"])
def written(request, scratch):
    """The values a store gives back after the same writes."""
    if request.param == "memory":
        store = MemoryStore()
        write(store)
        return read_memory(store)
    write(FolderStore(scratch, "s1", n_cells=N_CELLS, n_layers=1))
    return read_folder(scratch)


def test_time_comes_back_as_int64_seconds(written):
    assert written["time"].dtype == np.int64
    np.testing.assert_array_equal(written["time"], TIME)


def test_a_head_field_is_float32_rounded_with_sentinels_masked(written):
    assert written["head"].dtype == np.float32
    np.testing.assert_array_equal(written["head"], EXPECTED_HEAD)


def test_a_budget_field_keeps_its_sign(written):
    assert written["budget_drain"].dtype == np.float32
    np.testing.assert_array_equal(written["budget_drain"], DRAIN.astype(np.float32))
    assert (written["budget_drain"] <= 0).all()


def test_a_static_array_comes_back_unchanged(written):
    assert written["interfaces"].dtype == np.float64
    np.testing.assert_array_equal(written["interfaces"], INTERFACES)


def test_the_final_state_stays_in_float64(written):
    assert written["state"].dtype == np.float64
    np.testing.assert_array_equal(written["state"], STATE)


def test_a_budgets_table_comes_back_in_column_order(written):
    got = written["budgets"]
    assert list(got.columns) == [
        "timestep",
        "zone_id",
        "term",
        "flux_in",
        "flux_out",
        "unit",
    ]
    assert got["timestep"].tolist() == [0, 1]
    assert got["term"].tolist() == ["budget_recharge", "budget_drain"]
    assert got["flux_out"].tolist() == [0.0, 1.5]


def test_the_two_stores_agree_number_for_number(scratch):
    memory = MemoryStore()
    write(memory)
    folder = FolderStore(scratch, "s1", n_cells=N_CELLS, n_layers=1)
    write(folder)
    a, b = read_memory(memory), read_folder(scratch)
    assert a.keys() == b.keys()
    for key in ("time", "head", "budget_drain", "interfaces", "state"):
        np.testing.assert_array_equal(a[key], b[key], err_msg=key)
    pd.testing.assert_frame_equal(
        a["budgets"].reset_index(drop=True), b["budgets"].reset_index(drop=True), check_dtype=False
    )


def test_exact_precision_keeps_float64_in_both_stores(scratch):
    memory = MemoryStore(precision="exact")
    folder = FolderStore(scratch, "s1", n_cells=N_CELLS, n_layers=1, precision="exact")
    for store in (memory, folder):
        store.write_time(TIME)
        store.write_field("head", HEAD)
    import zarr

    on_disk = zarr.open_group(str(scratch / "fields.zarr"), mode="r")["head"][...]
    assert memory.fields["head"].dtype == on_disk.dtype == np.float64
    assert memory.fields["head"][0, 0, 2] == on_disk[0, 0, 2] == 130.123456789
    assert np.isnan(memory.fields["head"][1, 0, 1]) and np.isnan(on_disk[1, 0, 1])


def test_a_table_written_twice_keeps_both_rows_in_memory_and_the_last_on_a_key(scratch):
    memory = MemoryStore()
    memory.write_table("budgets", BUDGETS)
    memory.write_table("budgets", BUDGETS)
    assert len(memory.tables["budgets"]) == 4  # memory appends, it has no key merge
    folder = FolderStore(scratch, "s1", n_cells=N_CELLS, n_layers=1)
    folder.write_table("budgets", BUDGETS)
    changed = BUDGETS.assign(flux_in=[9.0, 9.0])
    folder.write_table("budgets", changed)
    frame = pd.read_parquet(scratch / "tables" / "budgets.parquet")
    assert len(frame) == 2
    assert frame["flux_in"].tolist() == [9.0, 9.0]


@pytest.mark.parametrize("cls", [MemoryStore, FolderStore])
def test_each_store_declares_every_method_of_the_port(cls):
    for method in STORE_METHODS:
        assert callable(getattr(cls, method, None)), f"{cls.__name__}.{method}"
    assert all(hasattr(Store, method) for method in STORE_METHODS)


def test_study_options_forbids_extra_keys_and_describes_every_field():
    assert issubclass(Study, BaseModel)
    assert Study.model_config.get("extra") == "forbid"
    for field_name, info in Study.model_fields.items():
        assert info.description and info.description.strip(), field_name
    with pytest.raises(ValidationError):
        Study.model_validate({"no_such_key_xyz": 1})


@pytest.mark.parametrize("kind", ["memory", "folder"])
def test_a_store_refuses_unknown_fields_tables_and_columns_and_leaves_process_state_alone(
    kind, scratch
):
    import pyarrow  # noqa: F401
    import zarr  # noqa: F401

    store = (
        MemoryStore()
        if kind == "memory"
        else FolderStore(scratch, "s1", n_cells=N_CELLS, n_layers=1)
    )
    before = _process_state()
    write(store)
    assert _process_state() == before

    with pytest.raises(UnknownFieldError) as bad_field:
        store.write_field("no_such_field", np.zeros((1, 1, N_CELLS)))
    assert bad_field.value.code == "E901"

    with pytest.raises(ResultsError) as bad_table:
        store.write_table("no_such_table", pd.DataFrame({"a": [1]}))
    assert bad_table.value.code == "E901"

    with pytest.raises(ResultsError) as bad_column:
        store.write_table("budgets", pd.DataFrame({"bogus": [1]}))
    assert bad_column.value.code == "E901"
