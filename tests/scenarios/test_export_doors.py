"""The same export asked through the four doors gives the same file.

`[[export]]` of the project, `run.export` in a script, `hmp export`, and the verb a server calls
fill the same options, so the files hold the same content, whatever the door.
"""

from __future__ import annotations

import hashlib

import pytest
import xarray as xr

from hydromodpy.api import verbs
from hydromodpy.cli.main import main
from hydromodpy.config.load import load
from hydromodpy.pipeline.run import run
from tests.small_project import TEXT, small_file

ASKED = {
    "depth.tif": {"variable": ["water_table_depth"], "time": "2001-08-15"},
    "head.nc": {"variable": ["head"], "every": "run", "statistic": "mean"},
    "drain.csv": {"variable": ["drain_outflow"], "space": "catchment", "every": "month"},
    "budgets.csv": {"variable": ["budgets"]},
}


def toml_of(file: str, asked: dict) -> str:
    lines = [f"{key} = {value!r}".replace("'", '"') for key, value in asked.items()]
    return "\n".join(["", "[[export]]", f'file = "{file}"', *lines, ""])


@pytest.fixture(scope="module")
def done(tmp_path_factory):
    folder = tmp_path_factory.mktemp("doors")
    text = TEXT + "".join(toml_of(file, asked) for file, asked in ASKED.items())
    return run(load(small_file(folder, text)))


def digest_of(path) -> str:
    """The bytes of a file, a NetCDF being read, for it holds the date it was written."""
    if path.suffix != ".nc":
        return hashlib.sha256(path.read_bytes()).hexdigest()
    with xr.open_dataset(path) as data:
        attrs = {k: str(v) for k, v in data.attrs.items() if k not in ("date_created", "history")}
        arrays = [f"{name} {data[name].values.tobytes()!r}" for name in sorted(data.variables)]
        return hashlib.sha256(repr((sorted(attrs.items()), arrays)).encode()).hexdigest()


@pytest.mark.parametrize("file", ASKED)
def test_the_four_doors_write_the_same_file(done, file, capsys):
    asked = ASKED[file]
    by_toml = done.path / "exports" / file
    first = digest_of(by_toml)

    (by_script,) = done.export(**asked, file=f"script/{file}")
    words = [
        word
        for key, value in asked.items()
        for word in (*([] if key == "variable" else [f"--{key}"]), *_words(value))
    ]
    assert main(["export", str(done.path), *words, "--file", f"command/{file}"]) == 0
    by_command = done.path / "exports" / "command" / file
    capsys.readouterr()
    (by_verb,) = verbs.export(str(done.path), **asked, file=f"server/{file}")

    assert [digest_of(p) for p in (by_script, by_command, type(by_script)(by_verb))] == [first] * 3


def _words(value) -> list[str]:
    return value if isinstance(value, list) else [value]


def test_an_export_is_delivered_where_the_project_says(done, capsys):
    root = done.path.parent.parent
    done.export("budgets", file="sent.csv", deliver_to=["to_partner"])
    assert digest_of(root / "to_partner" / "sent.csv") == digest_of(
        done.path / "exports" / "sent.csv"
    )
    away = root.parent / "elsewhere"
    code = main(
        ["export", str(done.path), "budgets", "--file", "again.csv"]
        + ["--deliver-to", str(away), "--allow-root", str(root)]
    )
    assert code == 14 and "E107" in capsys.readouterr().err
    assert not away.exists()
