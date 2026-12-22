"""A small catchment that solves in a second: a plane of 100 cells with a drain and monthly recharge.

from tests.small_project import small
project = small(scratch, '[run] name = "dry"')     # sets are written like --set
"""

from __future__ import annotations

from pathlib import Path

from hydromodpy.config.load import load, read_assignments
from hydromodpy.config.schema import ProjectBase

TEXT = """\
[run]
name = "small"
start = 2001-01-01
end = 2001-12-31
step = "1 month"
first_period = "steady"

[site]
crs = "EPSG:2154"
synthetic = { size = [1000, 1000], cells = [10, 10], shape = "linear", base_elevation = 20, right_to_left_amplitude = 5 }

[model]
thickness = "30 m"
K = "1e-4 m/s"
Sy = 0.05
drain = true

[model.recharge]
values = [1.0, 0.4, 0.9, 1.6, 0.2, 0.0, 0.1, 0.0, 0.5, 1.2, 1.4, 0.7]
unit = "mm/day"
"""


def small_file(folder: Path, text: str = TEXT) -> Path:
    """The project file, written in `folder`."""
    folder.mkdir(parents=True, exist_ok=True)
    file = folder / "project.toml"
    file.write_text(text)
    return file


def small(folder: Path, *sets: str) -> ProjectBase:
    """The project of `folder`, with `key.path=value` laid over it."""
    file = folder / "project.toml"
    return load(file if file.is_file() else small_file(folder), set=read_assignments(sets))


def write_record(folder: Path, kind: str, unit: str, stations: dict) -> str:
    """A folder of chronicles, `{station: (x, y, series)}`, and the `--set` that loads it.

    `series` is a pandas Series with its dates.
    """
    place = folder / kind
    place.mkdir(parents=True, exist_ok=True)
    rows = ["id,x,y,crs"]
    for name, (x, y, series) in stations.items():
        rows.append(f"{name},{x},{y},EPSG:2154")
        table = series.rename("value").rename_axis("datetime").reset_index()
        table.to_csv(place / f"{kind}_file_{name}.csv", index=False)
    (place / f"{kind}_file_LOC.csv").write_text("\n".join(rows) + "\n")
    return f'data.{kind}.sources=[{{ source = "file", path = "{kind}", unit = "{unit}" }}]'
