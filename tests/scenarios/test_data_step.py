"""The data step of a run loads every kind [data] writes, offline, and stamps what it loaded.

The demo square with a dated window, a discharge chronicle read from CSV files, a synthetic
recharge and a lake abacus read from a CSV. `data_of` runs with a Call that allows no host,
so any source that would touch the network is refused before it runs.

The laws checked per kind: the written kinds load, every answer carries a provenance whose
digest is the checksum of the bytes read, the units are the internal SI ones, a dated
series covers the run window, a chronicle read from a file has as many samples as its file
has data rows, the stations that load lie in the watershed, and a lake abacus is monotone.
"""

from __future__ import annotations

import dataclasses
import warnings
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from hydromodpy.call import Bounds, Call
from hydromodpy.config.load import load
from hydromodpy.data.source import INTERNAL_UNIT, input_path
from hydromodpy.errors import ConfigError
from hydromodpy.io import sha256_file
from hydromodpy.pipeline.data import data_of
from hydromodpy.pipeline.prepare import prepare

PROJECT = Path(__file__).parent / "projects" / "demo_mf6.toml"
DAYS = pd.date_range("2000-01-01", "2000-12-31", freq="D")

CHRONICLE = (
    '[[data.discharge.sources]]\nsource = "file"\npath = "inputs/discharge"\nstations = ["A"]\n'
)
SYNTHETIC = '[[data.recharge.sources]]\nsource = "synthetic"\nvalues = [1.5]\n'
ABACUS = '[[data.lake_abacus.sources]]\nsource = "file"\npath = "abacus.csv"\n'


def write_inputs(root: Path) -> None:
    """The chronicle files and the abacus of one project folder."""
    folder = root / "inputs" / "discharge"
    folder.mkdir(parents=True)
    sawtooth = 0.008 + 0.02 * np.exp(-(np.arange(DAYS.size) % 20) / 5.0)
    (folder / "discharge_file_LOC.csv").write_text("id,x,y,unit,crs\nA,500,500,m3/s,EPSG:2154\n")
    pd.DataFrame({"datetime": DAYS.strftime("%Y-%m-%d"), "value": sawtooth}).to_csv(
        folder / "discharge_file_A.csv", index=False
    )
    pd.DataFrame(
        {
            "lake_id": ["l0"] * 4,
            "stage": [7.0, 8.0, 9.0, 10.0],
            "volume": [0.0, 100.0, 300.0, 600.0],
            "sarea": [100.0, 100.0, 200.0, 300.0],
        }
    ).to_csv(root / "abacus.csv", index=False)


def project(root: Path, data: str, gauge: str = "") -> object:
    text = PROJECT.read_text()
    # the rate of [model] goes when [data.recharge] loads one
    text = text.replace('recharge = { value = 0.8, unit = "mm/day" }', "recharge = {}")
    text = text + "\n[data]\n" + data
    if gauge:
        text = text.replace("[site.synthetic]", f'[site]\ngauge = "{gauge}"\n\n[site.synthetic]')
    path = root / "project.toml"
    path.write_text(text)
    return load(path)


def offline_call(root: Path) -> Call:
    return dataclasses.replace(Call.local(root), bounds=Bounds(hosts=frozenset()))


def build(root: Path, data: str, gauge: str = ""):
    """The site, the config and an offline call of one project folder."""
    write_inputs(root)
    config = project(root, data, gauge)
    call = offline_call(root)
    return prepare(config, call, until="site").site, config, call


def window_of(config) -> tuple[datetime, datetime]:
    """The run window of the project, from [run]."""
    return config.run.start, config.run.end


def source_path(config, variable: str, call: Call) -> Path:
    """The file the first source of a variable reads, resolved as the data step resolves it."""
    entry = getattr(config.data, variable).sources[0]
    return input_path(entry.path, variable, call)


def data_rows(path: Path) -> int:
    """The data rows of a chronicle CSV: its lines without the header."""
    with path.open() as stream:
        return sum(1 for _ in stream) - 1


@pytest.mark.parametrize(
    ("data", "variables"),
    [
        (CHRONICLE + SYNTHETIC + ABACUS, ["discharge", "recharge", "lake_abacus"]),
        (CHRONICLE, ["discharge"]),
    ],
    ids=["chronicle_synthetic_abacus", "chronicle_alone"],
)
def test_the_data_step_loads_the_written_kinds(scratch, data, variables):
    site, config, call = build(scratch, data)
    step = data_of(config, site, call)
    assert sorted(step.loaded) == sorted(variables)
    assert set(variables) <= set(step.kinds)

    start, end = window_of(config)
    for variable, loaded in step.loaded.items():
        # provenance: one entry per file, hashed as the bytes are read
        assert loaded.provenance, variable
        for one in loaded.provenance:
            assert one.source.startswith(variable)
            if one.path is not None:
                assert one.path.is_file() and one.sha256 == sha256_file(one.path)
        # the units are the internal SI ones
        for rec in loaded.records:
            assert rec.unit == INTERNAL_UNIT[variable], variable
        for ds in loaded.fields:
            for name in ds.data_vars:
                assert ds[name].attrs["units"] == INTERNAL_UNIT[variable], variable
        # a dated series covers the run window, one sampling step before its first stamp
        spans = [np.asarray(rec.stamps) for rec in loaded.records]
        spans += [np.asarray(ds["time"].values) for ds in loaded.fields if "time" in ds.coords]
        if variable in ("discharge", "recharge"):
            assert spans, variable
            for stamps in spans:
                step_days = np.diff(stamps).max() if stamps.size > 1 else np.timedelta64(0, "s")
                assert stamps.min() - step_days <= np.datetime64(start), variable
                assert stamps.max() >= np.datetime64(end), variable
        # a chronicle read from a file has as many samples as its file has rows
        if variable == "discharge":
            rows = data_rows(source_path(config, variable, call) / f"{variable}_file_A.csv")
            for rec in loaded.records:
                assert rec.stamps.size == rows, variable
        # the stations that load lie in the watershed
        if variable == "discharge":
            from pyproj import Transformer
            from shapely.geometry import Point

            watershed = site.polygons["watershed"]
            for rec in loaded.records:
                assert rec.x is not None, variable
                x, y = rec.x, rec.y
                if rec.crs and rec.crs != site.crs:
                    x, y = Transformer.from_crs(rec.crs, site.crs, always_xy=True).transform(x, y)
                assert watershed.intersects(Point(x, y)), (variable, rec.station_id)
        # a lake abacus is monotone: the stage rises, the volume and area never fall
        if variable == "lake_abacus":
            frame = loaded.features
            stage = frame["stage"].to_numpy(dtype=float)
            assert np.all(np.diff(stage) > 0), variable
            for column in ("volume", "sarea"):
                values = frame[column].to_numpy(dtype=float)
                assert np.all(np.diff(values) >= 0), (variable, column)
            assert len(frame) == data_rows(source_path(config, variable, call))


def test_an_optional_kind_nobody_wrote_is_absent_without_a_warning(scratch):
    """No lake series is written: the run goes on, and says nothing."""
    site, config, call = build(scratch, SYNTHETIC)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        step = data_of(config, site, call)
    assert not {"lake_inflow", "lake_withdrawal"} & (set(step.kinds) | set(step.loaded))


def test_an_offline_call_never_asks_the_gauge_area(scratch):
    """site.gauge names a station, but the call allows no host: the area check is skipped."""
    site, config, call = build(scratch, CHRONICLE, gauge="A")
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        data_of(config, site, call)


RUNOFF = (
    '[data.runoff]\n{station}[[data.runoff.sources]]\nsource = "file"\npath = "inputs/runoff"\n'
)


def write_two_runoffs(root: Path) -> None:
    folder = root / "inputs" / "runoff"
    folder.mkdir(parents=True)
    (folder / "runoff_file_LOC.csv").write_text(
        "id,x,y,unit,crs\nA,500,500,mm/day,EPSG:2154\nB,500,500,mm/day,EPSG:2154\n"
    )
    for name, rate in (("A", 1.0), ("B", 2.0)):
        table = pd.DataFrame({"datetime": DAYS.strftime("%Y-%m-%d"), "value": rate})
        table.to_csv(folder / f"runoff_file_{name}.csv", index=False)


@pytest.mark.parametrize(
    ("station", "read"), [("", ["A"]), ('station = "B"\n', ["B"])], ids=["gauge", "section"]
)
def test_a_catchment_series_reads_the_station_of_its_section_else_the_gauge(scratch, station, read):
    write_two_runoffs(scratch)
    site, config, call = build(scratch, CHRONICLE + RUNOFF.format(station=station), gauge="A")
    records = data_of(config, site, call).loaded["runoff"].records
    assert [r.station_id for r in records] == read


def test_a_source_that_names_another_station_than_the_gauge_is_refused(scratch):
    write_two_runoffs(scratch)
    other = RUNOFF.format(station="") + 'stations = ["B"]\n'
    site, config, call = build(scratch, CHRONICLE + other, gauge="A")
    with pytest.raises(ConfigError, match=r"E101: \[site\] gauge is A and a source of .*reads B"):
        data_of(config, site, call)
