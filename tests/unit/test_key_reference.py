"""The reference of the project file: every key has its place, its example and an answer to a search.

The pages, the search and `hmp explain` read the options classes. These tests hold what they need.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Annotated

import pytest
from pydantic import TypeAdapter

from hydromodpy.config.explain import example_of, facts_of
from hydromodpy.options import description_of

ROOT = Path(__file__).parents[2]
SEARCH = ROOT / "docs" / "source" / "_static" / "js" / "hmp-keys.js"
TABLES = ("table", "list of tables", "one table per name")
"""The forms of a key that its own keys show better than one line."""


@pytest.fixture(scope="module")
def pages():
    """The two modules of the documentation that walk the keys."""
    pytest.importorskip("sphinx")
    sys.path.insert(0, str(ROOT / "docs" / "source" / "_ext"))
    try:
        import keys
        import parameters
    finally:
        sys.path.pop(0)
    return keys, parameters


def described(keys) -> list:
    """Each key once, at the place that describes it."""
    return [key for key in keys.every_key().values() if not key.copy_of]


def test_every_key_has_its_own_anchor(pages):
    keys, parameters = pages
    urls = Counter(record["url"] for record in parameters.records())
    assert [url for url, times in urls.items() if times > 1] == []


def test_every_key_says_what_it_is_for(pages):
    keys, _ = pages
    assert [k.path for k in described(keys) if len(description_of(k.field).split()) < 3] == []


def test_every_key_shows_a_line_that_writes_it(pages):
    keys, _ = pages
    without = []
    for key in described(keys):
        facts = facts_of(key.path.split(".")[-1], key.field)
        if not facts["example"] and not facts["form"].endswith(TABLES):
            without.append(key.path)
    assert without == [], "give the field examples=[...]"


def test_every_example_is_accepted(pages):
    keys, _ = pages
    refused = []
    for key in described(keys):
        value = example_of(key.field)
        if value is not None:
            try:
                TypeAdapter(Annotated[key.field.annotation, key.field]).validate_python(value)
            except ValueError as error:
                refused.append(f"{key.path} = {value!r}: {error}")
    assert refused == []


ASKED = {
    "model.K": "model.K",
    "[model.K]": "model.K",
    "transport.porosity": "transport.<name>.porosity",
    "conductivity": "model.K",
    "HK": "model.K",
    "VKA": "model.Kv",
    "anisotropy": "model.K_over_Kv",
    "specific yield": "model.Sy",
    "time step": "run.step",
    "monthly": "run.step",
    "refine rivers": "mesh.rivers",
    "well pumping": "model.wells",
    "evaporation depth": "model.evapotranspiration.extinction_depth",
    "warm up": "run.spinup",
    "drain conductance": "model.drain.conductance",
    "outer_dvclose": "solver.outer_dvclose",
    "number of workers": "calibration.parallel",
    "colour of streams": "figures.style.colours.streams",
}
"""What a reader types, and a key that stands among the first three answers."""


def test_a_search_finds_the_key(pages, tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    _, parameters = pages
    (tmp_path / "keys.json").write_text(json.dumps(parameters.records()), encoding="utf-8")
    (tmp_path / "keys.mjs").write_text(SEARCH.read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "ask.mjs").write_text(
        'import { readFileSync } from "node:fs";\n'
        'import { find, prepare } from "./keys.mjs";\n'
        "const records = prepare(JSON.parse(readFileSync(process.argv[2])));\n"
        "const asked = JSON.parse(process.argv[3]);\n"
        "const first = asked.map((q) => find(records, q).slice(0, 3).map((r) => r.path));\n"
        "console.log(JSON.stringify(first));\n",
        encoding="utf-8",
    )
    ran = subprocess.run(
        [node, tmp_path / "ask.mjs", tmp_path / "keys.json", json.dumps(list(ASKED))],
        capture_output=True,
        text=True,
        check=True,
    )
    found = dict(zip(ASKED, json.loads(ran.stdout), strict=True))
    assert {q: found[q] for q, key in ASKED.items() if key not in found[q]} == {}
