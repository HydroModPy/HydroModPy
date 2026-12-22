"""The journal of a session: a cut last line, the versions, the known scores, strict JSON.

`trials.jsonl` holds one line per trial. A last line cut by a crash is no trial, and the next
open ends it so the following line starts on its own. A session that answers what is asked is
given back, a new question gets a new folder `_v<n>`. A score already written is found back by
the values of its trial, at the digits two of them share. What is written is strict JSON: an
infinite or an undefined number is null, never `NaN`.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hydromodpy.calibration.journal import (
    SCHEMA,
    Journal,
    Session,
    case_line,
    line_of,
    lines_of,
    mark_of,
    open_journal,
    open_session,
    sessions_named,
    status_of,
)
from hydromodpy.calibration.method import Score
from hydromodpy.errors import StoreError
from hydromodpy.io import read_document, write_document
from hydromodpy.platform import host_name

KEY = "digest-of-the-case"
VALUES = {"K": 1.5e-5}


def _line(trial: int, values: dict, score: Score | None, cost_line: bool = True) -> dict:
    return line_of(
        "all",
        None,
        trial,
        values,
        score,
        {"site": case_line(KEY, values, score, series=None)},
    )


@pytest.fixture
def root(scratch: Path) -> Path:
    """A project folder with one session of two trials."""
    journal = open_journal(scratch, "cal", "asked-1")
    journal.add(_line(1, VALUES, Score(cost=2.0, signed=-0.5, parts={"q": 2.0})))
    journal.add(_line(2, {"K": 9e-4}, Score(cost=1.0, signed=0.25, parts={"q": 1.0})))
    journal.write(status="completed")
    return scratch


def test_a_last_line_cut_by_a_crash_is_no_trial_and_the_next_open_ends_it(root):
    file = root / "sessions" / "cal" / "trials.jsonl"
    with file.open("a", encoding="utf-8") as opened:
        opened.write('{"trial": 3, "phase": "all", "valu')  # cut in the middle, no newline
    assert [line["trial"] for line in lines_of(root / "sessions" / "cal")] == [1, 2]
    Journal(root / "sessions" / "cal", {"asked": "asked-1"})  # the next open mends the line
    assert file.read_bytes().endswith(b"\n")
    assert [line["trial"] for line in lines_of(root / "sessions" / "cal")] == [1, 2]


def test_the_sessions_of_a_name_are_listed_oldest_first_and_a_new_question_gets_a_new_one(root):
    first = open_journal(root, "cal", "asked-1")
    assert isinstance(first, Session)  # completed, same question: given back
    second = open_journal(root, "cal", "asked-2")
    assert isinstance(second, Journal)
    assert second.path.name == "cal_v2"
    second.write(status="completed")
    assert [path.name for path in sessions_named(root, "cal")] == ["cal", "cal_v2"]
    third = open_journal(root, "cal", "asked-3")
    assert third.path.name == "cal_v3"


def test_a_score_already_written_is_found_back_by_the_values_of_its_trial(root):
    session = open_session(root / "sessions" / "cal")
    journal = Journal(session.path, dict(session.document))
    found = journal.known(KEY, VALUES)
    assert (
        found is not None
        and found.cost == 2.0
        and found.signed == -0.5
        and found.parts == {"q": 2.0}
    )
    assert journal.known(KEY, {"K": 3.3e-3}) is None
    # two values that agree on the digits of a TOML are one point
    assert journal.known(KEY, {"K": VALUES["K"] * (1 + 1e-13)}) is not None
    assert mark_of({"K": 1.0000000000001}) == mark_of({"K": 1.0})


def test_what_is_written_is_strict_json(root):
    file = root / "sessions" / "cal" / "trials.jsonl"
    session = open_session(root / "sessions" / "cal")
    journal = Journal(session.path, dict(session.document))
    with pytest.raises(ValueError):  # allow_nan=False refuses a NaN cost
        journal.add({"trial": 9, "cost": float("nan")})
    line = _line(3, {"K": 1e-5}, Score(cost=float("inf"), signed=float("nan")))
    assert line["cost"] is None and line["signed"] is None  # not finite: null
    lines = [json.loads(text) for text in file.read_text().splitlines()]
    assert [line["cost"] for line in lines] == [2.0, 1.0]  # what is there reads back


def test_a_document_of_another_version_is_refused(root):
    path = root / "doc.json"
    write_document(path, {"a": 1}, SCHEMA, "1")
    assert read_document(path, SCHEMA)["a"] == 1
    with pytest.raises(StoreError, match="E824.*version"):
        read_document(path, SCHEMA, version="2")


def test_a_running_session_of_a_gone_process_is_dead(root):
    document = read_document(root / "sessions" / "cal" / "session.json", SCHEMA)
    assert status_of(document) == "completed"
    gone = {"status": "running", "host": host_name(), "pid": 2**22}  # no process has this pid
    assert status_of(document | gone) == "dead"
    assert (
        status_of(document | {"status": "running", "host": "another-host", "pid": 1}) == "running"
    )
