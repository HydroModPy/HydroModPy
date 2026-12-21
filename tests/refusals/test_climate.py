"""Refusals of the climate sources and sections, one input per row."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import numpy as np
import pytest
from pydantic import ValidationError

from hydromodpy.call import Call
from hydromodpy.data import climate, recharge
from hydromodpy.data.source import Request
from hydromodpy.errors import ConfigError, DataError, NotFoundError

RUN = (datetime(2020, 1, 1), datetime(2020, 1, 4))


def req(root: Path, variable="recharge", start=None, end=None, bbox=None, crs="EPSG:2154"):
    return Request(variable, root / variable, bbox=bbox, crs=crs, start=start, end=end)


@pytest.mark.parametrize(
    ("section", "body", "words"),
    [
        (
            climate.TemperatureData,
            {"sources": [{"source": "explore2", "path": "a.nc"}]},
            "does not serve",
        ),
        (
            climate.EtpData,
            {"sources": [{"source": "sim2", "components": ["total"]}]},
            "no components",
        ),
        (
            climate.PrecipitationData,
            {"sources": [{"source": "sim2", "components": ["rain"]}]},
            "unknown",
        ),
        (climate.EtpData, {"sources": [{"source": "sim2"}], "formula": "oudin"}, "one of the two"),
        (climate.WindData, {"sources": [{"source": "file"}]}, "needs 'path'"),
        (climate.WindData, {"sources": [{"source": "sim2", "path": "a.nc"}]}, "reads no file"),
        (climate.WindData, {"sources": [{"source": "explore2"}]}, "needs 'path'"),
        (climate.WindData, {"sources": [{"source": "custom", "path": "a"}]}, "source"),
        (climate.WindData, {"date_start": "2020-01-01"}, "date_end is missing"),
        (
            recharge.RechargeData,
            {"sources": [{"source": "synthetic", "values": [1], "amplitude": 1}]},
            "period_days",
        ),
        (
            recharge.RechargeData,
            {"sources": [{"source": "synthetic", "values": [1], "offset": 1}]},
            "offset",
        ),
        (recharge.RechargeData, {"sources": [{"source": "synthetic"}]}, "values"),
        (
            recharge.RechargeData,
            {"sources": [{"source": "synthetic", "values": [1]}], "formula": "turc"},
            "one of the two",
        ),
    ],
)
def test_a_section_refuses(section, body, words):
    with pytest.raises(ValidationError, match=words):
        section.model_validate(body)


def test_volume_closure_needs_its_factor_and_a_gauge_for_a_window():
    with pytest.raises(ValidationError, match="turns on only with factor"):
        climate.VolumeClosureOptions.model_validate({})
    with pytest.raises(ValidationError, match="window is read only"):
        climate.VolumeClosureOptions.model_validate(
            {"factor": 1.1, "window": {"start": "2010-01-01", "end": "2011-01-01"}}
        )
    with pytest.raises(ValidationError, match="swap the two dates"):
        climate.VolumeClosureOptions.model_validate(
            {"factor": "gauge", "window": {"start": "2012-01-01", "end": "2011-01-01"}}
        )


def test_a_sim2_call_needs_a_period_and_a_box(scratch):
    fn = climate.SOURCES["etp_sim2"]
    spec = climate.Sim2Series(source="sim2")
    call = Call.bounded(scratch, hosts=())
    with pytest.raises(DataError) as caught:
        fn(spec, req(scratch, "etp", bbox=(0, 0, 1, 1)), call)
    assert caught.value.code == "E207"
    with pytest.raises(DataError) as caught:
        fn(spec, req(scratch, "etp", *RUN), call)
    assert caught.value.code == "E207"


def test_a_sim2_miss_is_refused_at_the_host_in_an_offline_call(scratch):
    fn = climate.SOURCES["etp_sim2"]
    with pytest.raises(ConfigError) as caught:
        fn(
            climate.Sim2Series(source="sim2"),
            req(scratch, "etp", *RUN, bbox=(1.0, 1.0, 2.0, 2.0)),
            Call.bounded(scratch, hosts=()),
        )
    assert caught.value.code == "E107" and "api.geosas.fr" in str(caught.value)


def test_a_box_in_another_crs_is_refused(scratch):
    with pytest.raises(DataError) as caught:
        fn = climate.SOURCES["etp_sim2"]
        fn(
            climate.Sim2Series(source="sim2"),
            req(scratch, "etp", *RUN, bbox=(1.0, 1.0, 2.0, 2.0), crs="EPSG:4326"),
            Call.local(scratch),
        )
    assert caught.value.code == "E207"


def test_a_missing_file_is_not_found(scratch):
    with pytest.raises(NotFoundError, match="path not found"):
        climate.SOURCES["runoff_file"](
            climate.FileSeries(source="file", path=Path("nothing.csv")),
            req(scratch, "runoff"),
            Call.local(scratch),
        )


def test_a_station_absent_from_the_location_file_is_refused(scratch):
    (scratch / "recharge_file_LOC.csv").write_text("id,x,y,crs,unit\nA,1,2,EPSG:2154,mm/day\n")
    (scratch / "recharge_file_A_20200101_20200102_D.csv").write_text(
        "datetime,value\n2020-01-01,1\n"
    )
    with pytest.raises(DataError, match="absent from") as caught:
        climate.SOURCES["recharge_file"](
            climate.FileSeries(source="file", path=Path("."), station_ids=["NOPE"]),
            req(scratch, "recharge", *RUN),
            Call.local(scratch),
        )
    assert caught.value.code == "E204"


def test_the_source_unit_of_a_climate_chronicle_is_left_to_the_grids(scratch):
    # A climate file source passes no default unit: the station's own unit wins, else the
    # internal unit of the variable is used with a warning.
    (scratch / "recharge_file_LOC.csv").write_text("id,x,y,crs,unit\nA,1,2,EPSG:2154,mm/day\n")
    (scratch / "recharge_file_A_20200101_20200102_D.csv").write_text(
        "datetime,value\n2020-01-01,1\n"
    )
    loaded = climate.SOURCES["recharge_file"](
        climate.FileSeries(source="file", path=Path("."), source_unit="m/s"),
        req(scratch),
        Call.local(scratch),
    )
    assert loaded.records[0].values.tolist() == [1.0]


def test_a_missing_unit_is_taken_as_the_internal_unit_with_a_warning(scratch):
    (scratch / "recharge_file_LOC.csv").write_text("id,x,y,crs\nA,1,2,EPSG:2154\n")
    (scratch / "recharge_file_A_20200101_20200102_D.csv").write_text(
        "datetime,value\n2020-01-01,1\n2020-01-02,2\n"
    )
    loaded = climate.SOURCES["recharge_file"](
        climate.FileSeries(source="file", path=Path(".")), req(scratch), Call.local(scratch)
    )
    assert loaded.records[0].values.tolist() == [1.0, 2.0]
    assert "read in mm/day" in loaded.warnings[0]


def test_two_chronicles_that_both_cover_the_run_are_refused(scratch):
    (scratch / "recharge_file_LOC.csv").write_text("id,x,y,crs,unit\nA,1,2,EPSG:2154,mm/day\n")
    for name in (
        "recharge_file_A_20200101_20201231_D.csv",
        "recharge_file_A_20190101_20201231_M.csv",
    ):
        (scratch / name).write_text("datetime,value\n2020-01-01,1\n2020-01-02,2\n")
    with pytest.raises(DataError, match="cover the run"):
        climate.SOURCES["recharge_file"](
            climate.FileSeries(source="file", path=Path(".")),
            req(scratch, start=datetime(2020, 1, 1), end=datetime(2020, 6, 1)),
            Call.local(scratch),
        )


def test_a_netcdf_without_nodata_is_refused(scratch):
    import xarray as xr

    grid = xr.Dataset(
        {"recharge": (("time", "y", "x"), np.ones((2, 2, 2)))},
        coords={
            "time": [datetime(2020, 1, 1), datetime(2020, 1, 2)],
            "y": [0.0, 1.0],
            "x": [0.0, 1.0],
        },
    )
    grid["recharge"].attrs["units"] = "mm/day"
    path = scratch / "grid.nc"
    grid.to_netcdf(path)
    with pytest.raises(DataError, match="nodata") as caught:
        climate.SOURCES["recharge_file"](
            climate.FileSeries(source="file", path=path),
            req(scratch, "recharge", datetime(2020, 1, 1), datetime(2020, 12, 31)),
            Call.local(scratch),
        )
    assert caught.value.code == "E201"


def test_a_geotiff_without_nodata_is_refused(scratch):
    import rasterio
    from rasterio.transform import from_origin

    path = scratch / "static.tif"
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        width=2,
        height=2,
        count=1,
        dtype="float64",
        crs="EPSG:2154",
        transform=from_origin(0.0, 2.0, 1.0, 1.0),
    ) as dst:
        dst.write(np.ones((2, 2)), 1)
    with pytest.raises(DataError, match="nodata"):
        climate.SOURCES["recharge_file"](
            climate.FileSeries(source="file", path=path),
            req(scratch, "recharge"),
            Call.local(scratch),
        )


@pytest.mark.parametrize(
    ("kw", "words"),
    [
        ({"calendar": "360_day"}, "360_day"),
    ],
)
def test_explore2_refuses_a_file_it_cannot_read(scratch, kw, words):
    from tests.unit.test_climate import explore2_file

    file = scratch / "e.nc"
    explore2_file(file, **kw)
    variable = "precipitation"
    with pytest.raises(DataError, match=words):
        climate.SOURCES[f"{variable}_explore2"](
            climate.Explore2Series(source="explore2", path=file),
            req(
                scratch,
                variable,
                datetime(2020, 1, 2),
                datetime(2020, 1, 5),
                (350000.0, 6788000.0, 352500.0, 6790500.0),
            ),
            Call.local(scratch),
        )


def test_explore2_refuses_a_run_the_file_does_not_cover(scratch):
    from tests.unit.test_climate import explore2_file

    file = scratch / "e.nc"
    explore2_file(file)
    with pytest.raises(DataError, match="no day between") as caught:
        climate.SOURCES["precipitation_explore2"](
            climate.Explore2Series(source="explore2", path=file),
            req(
                scratch,
                "precipitation",
                datetime(2030, 1, 1),
                datetime(2030, 1, 5),
                (350000.0, 6788000.0, 352500.0, 6790500.0),
            ),
            Call.local(scratch),
        )
    assert caught.value.code == "E206"


def test_a_synthetic_list_of_the_wrong_length_is_refused():
    with pytest.raises(DataError, match="one number, or one per sample") as caught:
        recharge.synthetic(
            recharge.SyntheticSource(source="synthetic", values=[1.0, 2.0]),
            req(Path("/x"), start=datetime(2020, 1, 1), end=datetime(2020, 1, 5)),
            Call.local("/"),
        )
    assert caught.value.code == "E201"
