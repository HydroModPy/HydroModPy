"""The names, the options and the files of the figures, without a run."""

from __future__ import annotations

import inspect
from datetime import date
from typing import Annotated, get_origin

import pytest
from matplotlib.figure import Figure

from hydromodpy.config.figures import FiguresOptions
from hydromodpy.errors import DisplayError
from hydromodpy.fields import FIELDS, SERIES
from hydromodpy.figures import FIGURES, theme
from hydromodpy.figures.quantities import SHOWN, shown
from hydromodpy.figures.request import options_class, options_of, subject_of, write

SUBJECTS = {"run", "session", "sites"}


@pytest.mark.parametrize("variable", sorted({*FIELDS, *SERIES}))
def test_every_variable_has_a_unit_to_show(variable):
    known = (FIELDS | SERIES)[variable]
    assert known.quantity in SHOWN
    assert shown(variable).label


@pytest.mark.parametrize("name", sorted(FIGURES))
def test_every_figure_says_what_it_draws_and_what_its_options_are(name):
    assert subject_of(name) in SUBJECTS
    assert options_class(name).__doc__.endswith(".")
    _, *options = inspect.signature(FIGURES[name], eval_str=True).parameters.values()
    for option in options:
        assert get_origin(option.annotation) is Annotated, option.name
    options_class(name).model_json_schema()  # a form of a server reads it


REFUSED = [
    ("hydrogaph", {}, "E701", "no figure 'hydrogaph', did you mean hydrograph?"),
    ("hydrograph", {"scal": "log"}, "E700", "hydrograph: no option 'scal', did you mean scale?"),
    ("hydrograph", {"scale": "ln"}, "E700", "hydrograph: scale: "),
    (
        "map",
        {"variable": "water_table_dept"},
        "E701",
        "no variable 'water_table_dept', did you mean",
    ),
    ("map", {"overlays": ["stream"]}, "E701", "no overlay 'stream', did you mean streams?"),
    ("particle_tracks", {"variable": "hed"}, "E701", "no variable 'hed', did you mean head?"),
    ("ensemble_band", {"variable": "flow"}, "E701", "no variable 'flow'"),
]


@pytest.mark.parametrize(("name", "options", "code", "sentence"), REFUSED)
def test_a_wrong_name_or_option_is_refused(name, options, code, sentence):
    with pytest.raises(DisplayError) as refused:
        options_of(name, options)
    assert refused.value.code == code
    assert refused.value.message.startswith(sentence)


def test_a_bare_date_of_toml_is_read_as_its_text():
    assert options_of("map", {"time": date(2002, 10, 15)}).time == "2002-10-15"


def test_the_section_reads_a_name_of_your_own():
    asked = FiguresOptions(draw={"october": {"figure": "map", "variable": "head"}})
    assert asked.draw["october"]["figure"] == "map"


def test_the_section_refuses_before_the_solve():
    with pytest.raises(ValueError, match="draw.hydrogaph: no figure 'hydrogaph', did you mean"):
        FiguresOptions(draw={"hydrogaph": {}})
    with pytest.raises(ValueError, match="draw.q: hydrograph: no option 'scal'"):
        FiguresOptions(draw={"q": {"figure": "hydrograph", "scal": "log"}})
    for wrong in (3, ["map"]):
        with pytest.raises(ValueError, match="draw.q: figure = .* is not a name"):
            FiguresOptions(draw={"q": {"figure": wrong}})


def test_a_figure_is_saved_in_each_format(tmp_path):
    files = write(Figure(), tmp_path / "figures" / "one", ("png", "svg", "pdf"))
    assert [f.name for f in files] == ["one.png", "one.svg", "one.pdf"]
    assert all(f.stat().st_size > 0 for f in files)


def test_the_style_of_the_project_is_checked_by_name():
    asked = FiguresOptions(style={"colours": {"simulated": "teal"}, "print_dpi": 600})
    assert asked.style.colours.simulated == "teal"
    with pytest.raises(ValueError, match="simulted"):
        FiguresOptions(style={"colours": {"simulted": "teal"}})
    with pytest.raises(ValueError, match="'tael' is not a colour"):
        FiguresOptions(style={"colours": {"simulated": "tael"}})


def test_a_figure_is_drawn_with_the_style_it_gets_and_not_as_an_option():
    assert "style" not in options_class("hydrograph").model_fields
    style = FiguresOptions(style={"screen_dpi": 90, "single_width": 60}).style
    figure, _ = theme.new_figure("single", 1.0, style=style)
    assert figure.dpi == 90
    assert figure.get_size_inches()[0] == pytest.approx(60 / 25.4)
    assert theme.style_of(figure) == style
    assert theme.style_of(Figure()) == theme.Style()
