"""What the installed distribution ships: entry points, package data, and the image of a run.

The wheel and the sdist are built by CI from this tree; here the checks read the
installed `hydromodpy` distribution, so they hold for an editable install and for
a wheel alike. The last test is matrix line X19: the tag and the digest of the
Docker image reach the record of a run through `HMP_IMAGE_TAG` and
`HMP_IMAGE_DIGEST`.
"""

from __future__ import annotations

import ast
import importlib.resources
import re
import sys
import tomllib
from importlib.metadata import entry_points
from itertools import chain
from pathlib import Path

import pytest

from hydromodpy.api.examples import starter
from hydromodpy.config.load import load
from hydromodpy.platform import bin_dir, binary_name
from hydromodpy.runs.run import open as open_run

TAG = "2.0.3.dev0"
DIGEST = "sha256:" + "a" * 64

PACKAGE_DATA = (
    "py.typed",
    "changes.toml",
    "api/starters/synthetic.toml",
    "api/starters/dem.toml",
    "api/starters/france.toml",
    "api/starters/catchment.toml",
    "data/departement.gpkg",
)


ROOT = Path(__file__).parents[2]


def test_the_console_scripts_name_the_cli():
    scripts = entry_points(group="console_scripts")
    for name in ("hmp", "hydromodpy"):
        point = scripts.select(name=name)
        assert len(point) == 1
        assert point[name].value == "hydromodpy.cli.main:main"


def test_every_package_the_library_imports_is_declared():
    """A machine that has more than what is declared would not see the miss."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    lines = [*project["dependencies"], *chain(*project["optional-dependencies"].values())]
    asked = {re.split(r"[\[<>=!~ ;]", line)[0].lower() for line in lines}
    names = {"PIL": "pillow", "sklearn": "scikit-learn"}
    found = {"netcdf4"}  # the engine xarray is asked for by its name
    for file in (ROOT / "hydromodpy").rglob("*.py"):
        for node in ast.walk(ast.parse(file.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                found |= {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                found.add(node.module.split(".")[0])
    outside = found - set(sys.stdlib_module_names) - {"hydromodpy"}
    missing = {names.get(name, name).lower().replace("_", "-") for name in outside} - asked
    assert not missing, f"imported and not declared in pyproject.toml: {sorted(missing)}"


def test_the_package_data_is_in_the_installed_distribution():
    root = importlib.resources.files("hydromodpy")
    for name in PACKAGE_DATA:
        assert (root / name).is_file(), f"{name} is not shipped with the package"


def test_the_starter_of_the_installed_package_loads(scratch):
    file = starter(scratch)
    project = load(file)
    assert project.run.name == "demo"
    assert project.site.synthetic is not None


def test_the_annex_is_not_in_this_distribution():
    # The annex installs beside the checkout as its own package, never inside this one.
    from importlib import metadata

    shipped = metadata.files("hydromodpy") or []
    assert not any("hydromodpy_annex" in str(f) for f in shipped)


@pytest.mark.binary
def test_the_record_of_a_run_names_the_image_of_the_container(scratch, monkeypatch):
    if not (bin_dir() / binary_name("mf6")).is_file():
        pytest.skip("no MODFLOW 6 binary on this machine")
    monkeypatch.setenv("HMP_IMAGE_TAG", TAG)
    monkeypatch.setenv("HMP_IMAGE_DIGEST", DIGEST)
    played = load(starter(scratch))
    from hydromodpy.pipeline.run import run

    result = run(played)
    assert result.status == "completed"
    provenance = open_run(result.path).provenance()
    assert provenance["image"] == {"tag": TAG, "digest": DIGEST}
