"""The board of a [sites] launch reads the journal lines and the progress files.

Without a terminal it prints one line per prepare and per finished case, with the
counts and the time left. On a terminal it draws the bars and one row per running
case, with the stress periods MODFLOW has solved.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from rich.console import Console

from hydromodpy.cli.launch_board import LaunchBoard


def _start(n_cases: int = 3, parallel: int = 2) -> dict:
    return {
        "event": "launch_start",
        "plan_hash": "7c1d23fa",
        "n_cases": n_cases,
        "parallel": parallel,
    }


def test_without_a_terminal_it_prints_one_line_per_prepare_and_per_case(
    capsys: pytest.CaptureFixture[str],
) -> None:
    board = LaunchBoard(live=False)
    with board:
        board(_start())
        board({"event": "prepare_start", "case_id": "a-p1"})
        board({"event": "prepare_end", "case_id": "a-p1", "status": "completed"})
        for case in ("a-p2", "a-p3"):
            board({"event": "prepare_end", "case_id": case, "status": "completed", "like": "a-p1"})
        board({"event": "lockfile", "path": "hydromodpy.lock"})
        board({"event": "case_start", "case_id": "a-p1"})
        board({"event": "case_end", "case_id": "a-p1", "status": "completed"})
        board({"event": "case_start", "case_id": "a-p2"})
        board({"event": "case_end", "case_id": "a-p2", "status": "failed"})

    lines = capsys.readouterr().err.splitlines()
    assert lines[0] == "[launch] plan 7c1d23fa: 3 cases, 2 side by side"
    assert lines[1].startswith("[prepare] a-p1: completed in ")
    assert lines[2].startswith("[prepare] 3 cases ready from 1 prepare in ")
    assert lines[3].startswith("[1/3] completed a-p1")
    assert "1 completed, 0 not, 0 running, about" in lines[3]
    assert lines[4].startswith("[2/3] failed    a-p2")
    assert len(lines) == 5


def test_a_bad_line_never_stops_the_launch(capsys: pytest.CaptureFixture[str]) -> None:
    board = LaunchBoard(live=False)
    with board:
        board({"event": "launch_start", "n_cases": "many"})

    assert capsys.readouterr().err == ""


def test_the_board_shows_the_periods_a_running_case_solved(tmp_path: Path) -> None:
    events = tmp_path / "a-p1.run.ndjson"
    lines = [
        {"stage": "prepare_solver", "step": None, "of": None},
        {"stage": "Solving stress periods", "step": 6209, "of": 12418},
    ]
    events.write_text("\n".join(json.dumps(line) for line in lines) + "\n{torn", encoding="utf-8")
    board = LaunchBoard(live=False)
    board(_start())
    board({"event": "case_start", "case_id": "a-p1", "progress": str(events)})
    board({"event": "case_start", "case_id": "a-p2"})

    console = Console(width=120, record=True, force_terminal=True)
    console.print(board)
    text = console.export_text()

    assert "7c1d23fa" in text
    assert "0/3" in text
    assert "a-p1" in text and "Solving stress periods" in text and "6209/12418" in text
    assert "a-p2" in text and "run" in text


def _text(board: LaunchBoard, height: int = 40) -> str:
    console = Console(width=120, height=height, record=True, force_terminal=True)
    console.print(board)
    return console.export_text()


@pytest.mark.parametrize(
    "content",
    [None, "", "[1, 2]\n3\n{torn"],
    ids=["missing file", "empty file", "no json object"],
)
def test_a_progress_file_without_an_event_gives_the_step_of_its_phase(
    tmp_path: Path, content: str | None
) -> None:
    events = tmp_path / "a-p1.run.ndjson"
    if content is not None:
        events.write_text(content, encoding="utf-8")
    board = LaunchBoard(live=False)
    board(_start())
    board({"event": "case_start", "case_id": "a-p1", "progress": str(events)})

    text = _text(board)

    assert "a-p1" in text and "run" in text
    assert "/" not in text.split("a-p1", 1)[1].split("\n", 1)[0]


def test_a_skipped_case_counts_as_finished(capsys: pytest.CaptureFixture[str]) -> None:
    board = LaunchBoard(live=False)
    board(_start(n_cases=2))
    board({"event": "case_skipped", "case_id": "a-p1"})
    board({"event": "case_start", "case_id": "a-p2"})
    board({"event": "case_end", "case_id": "a-p2", "status": "completed"})

    lines = capsys.readouterr().err.splitlines()
    assert lines[-1].startswith("[2/2] completed a-p2")
    assert "1 completed, 1 not, 0 running" in lines[-1]


def test_the_prepare_summary_names_the_failed_prepares(
    capsys: pytest.CaptureFixture[str],
) -> None:
    board = LaunchBoard(live=False)
    board(_start(n_cases=2))
    board({"event": "prepare_end", "case_id": "a-p1", "status": "completed"})
    board({"event": "prepare_end", "case_id": "a-p2", "status": "failed"})
    board({"event": "lockfile"})

    last = capsys.readouterr().err.splitlines()[-1]
    assert last.startswith("[prepare] 2 cases ready from 2 prepares, 1 failed in ")


def test_the_board_shows_the_prepare_phase_while_it_runs_and_when_it_is_done() -> None:
    board = LaunchBoard(live=False)
    board(_start(n_cases=3))
    board({"event": "prepare_start", "case_id": "a-p1"})
    board({"event": "prepare_start", "case_id": "a-p2"})
    board({"event": "prepare_end", "case_id": "a-p1", "status": "completed"})

    assert "1 cases ready, 1 preparing" in _text(board)

    board({"event": "prepare_end", "case_id": "a-p2", "status": "completed"})
    board({"event": "lockfile"})

    text = _text(board)
    assert "2 cases ready from 2 prepares in " in text
    assert "preparing" not in text


def test_the_board_lists_the_last_three_failures_and_counts_the_rest() -> None:
    board = LaunchBoard(live=False)
    board(_start(n_cases=5))
    for i in range(1, 6):
        board({"event": "case_start", "case_id": f"a-p{i}"})
        board({"event": "case_end", "case_id": f"a-p{i}", "status": "failed"})

    text = _text(board)

    assert "not completed: a-p3, a-p4, a-p5 and 2 more" in text


def test_the_board_folds_the_rows_past_the_terminal_height(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hydromodpy.core.console import progress

    monkeypatch.setattr(progress, "console", Console(width=120, height=5, force_terminal=True))
    board = LaunchBoard(live=False)
    board(_start(n_cases=6, parallel=6))
    for i in range(1, 7):
        board({"event": "case_start", "case_id": f"a-p{i}"})

    text = _text(board)

    assert "… and 3 more" in text
    assert "a-p3" in text and "a-p4" not in text


def test_on_a_terminal_the_board_draws_live_and_prints_no_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io

    from hydromodpy.core.console import progress

    stream = io.StringIO()
    console = Console(file=stream, width=100, height=30, force_terminal=True)
    monkeypatch.setattr(progress, "live_enabled", lambda: True)
    monkeypatch.setattr(progress, "console", console)

    board = LaunchBoard(live=True)
    with board as entered:
        assert entered is board
        assert board._live is not None
        board(_start())
        board({"event": "case_start", "case_id": "a-p1"})

    assert "7c1d23fa" in stream.getvalue()
    assert "a-p1" in stream.getvalue()
