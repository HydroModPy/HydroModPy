"""`[figures]` draws at the end of a run, never touches its numbers, and never the process."""

from __future__ import annotations

import shutil
import threading
from pathlib import Path

import matplotlib
import pytest

from hydromodpy.api.verbs import figure, report, subject_named
from hydromodpy.errors import DisplayError, HmpError, NotFoundError
from hydromodpy.figures.request import FIGURES, draw, options_class, subject_of
from hydromodpy.pipeline.run import run
from hydromodpy.runs import open as open_run
from tests.small_project import small

DEPTH = (
    'figures.draw.depth={ figure = "map", variable = "water_table_depth", overlays = ["outline"] }'
)
WRONG = 'figures.draw.stage={ figure = "map", variable = "stage" }'


@pytest.fixture(scope="module")
def drawn(tmp_path_factory):
    """A run with two figures in two formats."""
    sets = [DEPTH, "figures.draw.hydrograph={}", 'figures.formats=["png", "svg"]']
    return run(small(tmp_path_factory.mktemp("drawn"), *sets))


def test_the_figures_are_in_the_folder_of_the_run(drawn):
    names = sorted(f.name for f in (drawn.path / "figures").iterdir())
    assert names == ["depth.png", "depth.svg", "hydrograph.png", "hydrograph.svg"]


def test_the_figures_are_outside_the_seal(drawn):
    (drawn.path / "figures" / "depth.png").unlink()
    assert drawn.problems() == []


def test_another_figure_does_not_solve_again(drawn):
    root = drawn.path.parent.parent
    again = run(small(root, "figures.draw.hydrograph={}", 'figures.formats=["pdf"]'))
    assert again.run_id == drawn.run_id
    assert (drawn.path / "figures" / "hydrograph.pdf").is_file()


def test_a_figure_that_fails_warns_and_the_run_is_complete(scratch):
    with pytest.warns(UserWarning, match="figure stage is not drawn"):
        done = run(small(scratch, WRONG, "figures.draw.hydrograph={}"))
    assert done.status == "completed"
    assert (done.path / "figures" / "hydrograph.png").is_file()


def test_on_error_raise_still_seals_the_run(scratch):
    with pytest.raises(DisplayError, match="figure stage is not drawn"):
        run(small(scratch, WRONG, 'figures.on_error="raise"'))
    assert open_run(scratch / "runs" / "small").status == "completed"


def test_a_run_writes_its_report_with_the_figures_it_asked(scratch):
    done = run(small(scratch, DEPTH, "figures.report=true"))
    page = done.path / "figures" / "report.html"
    text = page.read_text(encoding="utf-8")
    assert (
        "<b>Figure 1.</b>" in text and "water_table_depth, overlays = [&#x27;outline&#x27;]" in text
    )
    assert "Figures not drawn" in text and "lake_budget" in text
    assert "<script" not in text
    # the report made again by hand is the same page
    again = report(str(done.path), str(scratch / "again.html"))["report"]
    assert Path(again).read_text(encoding="utf-8").count("<img") == text.count("<img")


@pytest.mark.parametrize("on_error", ["warn", "raise"])
def test_a_report_that_fails_leaves_the_run_complete(scratch, on_error):
    # a folder sits where the page goes
    run(small(scratch))
    (scratch / "runs" / "small" / "figures" / "report.html").mkdir(parents=True)
    project = small(scratch, "figures.report=true", f'figures.on_error="{on_error}"')
    expected = (
        pytest.warns(UserWarning, match="report is not drawn")
        if on_error == "warn"
        else pytest.raises(DisplayError, match="report is not drawn")
    )
    with expected:
        run(project)
    assert open_run(scratch / "runs" / "small").status == "completed"


def test_a_verb_draws_a_figure_and_a_report(drawn, tmp_path):
    path = str(drawn.path)
    listed = figure(path)
    assert set(listed["draws"]) == {"run"} and "map" in set(listed["figure"])
    (file,) = figure(path, "hydrograph", set=["scale=log"], file=str(tmp_path / "q"))
    assert file.endswith("q.png")
    page = report(path, str(tmp_path / "report.html"), figure=["map", "hydrograph"])["report"]
    text = Path(page).read_text(encoding="utf-8")
    assert text.count("<img") == 2 and "http" not in text.split("The project file of this run")[0]


@pytest.mark.parametrize("name", [name for name in FIGURES if subject_of(name) == "run"])
def test_a_figure_changes_nothing_of_matplotlib(name, drawn):
    before = dict(matplotlib.rcParams), matplotlib.get_backend()
    options = {"variable": "head"} if "variable" in options_class(name).model_fields else {}
    try:
        draw(name, drawn, options)
    except HmpError as refused:  # this small run has no lake, no particle and no record
        assert refused.code in ("E700", "E002")
    assert (dict(matplotlib.rcParams), matplotlib.get_backend()) == before


def test_two_threads_draw_without_changing_matplotlib(drawn, tmp_path):
    before = dict(matplotlib.rcParams), matplotlib.get_backend()
    gate, errors = threading.Barrier(2), []

    def work(tag: str) -> None:
        try:
            gate.wait(timeout=60)
            for name in ("hydrograph", "map"):
                figure(str(drawn.path), name, file=str(tmp_path / tag / name))
        except BaseException as error:  # noqa: BLE001 - a thread hides its error
            errors.append(error)

    threads = [threading.Thread(target=work, args=(tag,)) for tag in "ab"]
    for one in threads:
        one.start()
    for one in threads:
        one.join()
    assert errors == []
    assert (dict(matplotlib.rcParams), matplotlib.get_backend()) == before
    for name in ("hydrograph", "map"):
        first, second = (tmp_path / tag / f"{name}.png" for tag in "ab")
        assert first.read_bytes() == second.read_bytes()


def test_a_run_whose_name_holds_a_dot_is_a_run(drawn, tmp_path):
    folder = tmp_path / "K1.5"
    shutil.copytree(drawn.path, folder)
    assert subject_named(folder).path == folder


def test_a_text_option_given_as_a_number_stays_a_text(drawn, tmp_path):
    with pytest.raises(NotFoundError, match="keeps no record, so none of 123"):
        figure(str(drawn.path), "hydrograph", set=["station=123"], file=str(tmp_path / "h"))
