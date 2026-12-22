"""What a run keeps of what it read: the records, the grids of weather, the soil columns."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
import xarray as xr

from hydromodpy.data.source import Loaded, Record
from hydromodpy.pipeline.inputs import SOIL_SERIES, write_inputs
from hydromodpy.runs.identity import files_named
from hydromodpy.runs.zarr_store import FolderStore

DAYS = np.arange("2001-01-01", "2001-01-04", dtype="datetime64[D]")


@pytest.fixture
def kept(scratch):
    """Write the inputs of a run, then give its records and its opener of groups."""

    def write(loaded, soil=None):
        site = SimpleNamespace(crs="EPSG:2154", polygons=None)
        store = FolderStore(scratch, "a-run", n_cells=4, n_layers=1)
        write_inputs(store, loaded, soil, site)
        file = scratch / "tables" / "records.parquet"
        records = pd.read_parquet(file) if file.is_file() else None
        return records, lambda group: xr.open_zarr(
            scratch / "fields.zarr", group=group, consolidated=False
        )

    return write


def gridded(kind: str, values: np.ndarray) -> Loaded:
    data = xr.Dataset(
        {kind: (("time", "y", "x"), values)},
        coords={"time": DAYS.astype("datetime64[ns]"), "y": [15.0, 5.0], "x": [5.0, 15.0]},
    )
    return Loaded(kind, fields=(data.assign_attrs(crs="EPSG:2154"),))


def test_a_series_is_kept_as_it_was_read(kept):
    gauge = Record(DAYS, np.array([1.0, np.nan, 3.0]), "L/s", "hubeau", station_id="G1", x=4.0)
    records, _ = kept({"discharge": Loaded("discharge", records=(gauge,))})
    assert list(records["value"].fillna(-1)) == [1.0, -1.0, 3.0]
    assert set(records["unit"]) == {"L/s"} and set(records["station_id"]) == {"G1"}
    assert list(records["time"].dt.tz_localize(None)) == list(pd.DatetimeIndex(DAYS))


def test_a_grid_of_recharge_gives_its_mean_over_the_catchment_too(kept):
    values = np.arange(12.0).reshape(3, 2, 2)
    records, group = kept({"recharge": gridded("recharge", values), "pet": gridded("pet", values)})
    np.testing.assert_array_equal(group("forcing/recharge")["values"], values)
    np.testing.assert_array_equal(group("forcing/pet")["values"], values)
    assert set(records["variable"]) == {"recharge"}, "the demand is no water that enters"
    np.testing.assert_allclose(records["value"], values.mean(axis=(1, 2)))


def test_the_soil_is_kept_in_si_and_replaces_the_recharge(kept):
    daily = np.full((3, 2), 86.4)  # mm/day, 1e-6 m/s
    names = {series.attribute for series in SOIL_SERIES.values()}
    soil = SimpleNamespace(
        days=DAYS,
        x=np.array([5.0, 15.0]),
        y=np.array([10.0]),
        crs="EPSG:2154",
        recharge=daily.reshape(3, 1, 2),
        runoff=0.0 * daily.reshape(3, 1, 2),
        fluxes=SimpleNamespace(**dict.fromkeys(names, daily) | {"runoff_quick": None}),
        parameters=SimpleNamespace(ru_mm=np.array([100.0, 150.0])),
        columns=SimpleNamespace(
            cell_index=np.arange(2),
            class_index=np.zeros(2, int),
            x=np.array([5.0, 15.0]),
            y=np.array([10.0, 10.0]),
            cell_fraction=np.ones(2),
            basin_weight=np.array([0.25, 0.75]),
        ),
    )
    records, group = kept({}, soil)
    found = group("soil")
    np.testing.assert_allclose(found["recharge"], 1e-6)
    np.testing.assert_allclose(found["soil_storage"], 0.0864)
    np.testing.assert_array_equal(found["fast_runoff"], 0.0)
    np.testing.assert_allclose(found["capacity"], [0.1, 0.15])
    recharge = records[records["variable"] == "recharge"]
    np.testing.assert_allclose(recharge["value"], 86.4)
    assert set(recharge["source"]) == {"soil"}


@pytest.mark.parametrize(
    "parts", [[".shp", ".shx", ".dbf", ".prj"], [".SHP", ".SHX", ".DBF", ".PRJ"]]
)
def test_a_shapefile_is_all_its_files(scratch, parts):
    for extension in parts:
        (scratch / f"geo{extension}").write_text(extension)
    (scratch / "geology.dbf").write_text("another map")
    named = files_named({"path": Path(f"geo{parts[0]}")}, scratch)
    assert sorted(path.name for path in named) == sorted(f"geo{one}" for one in parts)


def test_each_grid_is_kept_in_the_unit_of_its_kind(kept):
    values = np.arange(12.0).reshape(3, 2, 2)
    wind, humidity = gridded("wind", values), gridded("humidity", values)
    parts = [
        gridded(f"radiation_{name}", values + k).fields[0]
        for k, name in enumerate(("atmospheric", "visible"))
    ]
    radiation = Loaded("radiation", fields=tuple(parts))
    _, group = kept({"wind": wind, "humidity": humidity, "radiation": radiation})
    assert group("forcing/wind")["values"].attrs["units"] == "m/s"
    assert group("forcing/humidity")["values"].attrs["units"] == "%"
    for k, name in enumerate(("atmospheric", "visible")):
        found = group(f"forcing/radiation_{name}")["values"]
        assert found.attrs["units"] == "MJ/m2/d"
        np.testing.assert_array_equal(found, values + k)


def test_one_radiation_alone_keeps_its_name(kept):
    visible = gridded("radiation_visible", np.ones((3, 2, 2)))
    _, group = kept({"radiation": Loaded("radiation", fields=visible.fields)})
    assert group("forcing/radiation_visible")["values"].attrs["units"] == "MJ/m2/d"
