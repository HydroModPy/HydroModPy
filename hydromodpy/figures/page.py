"""One HTML page that holds its figures and its tables, so it is sent as one file and opens anywhere.

The page has no script and loads nothing from the web.
"""

from __future__ import annotations

import base64
import io
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from html import escape
from pathlib import Path
from typing import Any

import pandas as pd
from matplotlib.figure import Figure

from hydromodpy.io import atomic_write_text

from .theme import style_of

STYLE = """
:root { --ink: #222; --muted: #555; --line: #d9dee2; --accent: #097083 }
* { box-sizing: border-box }
body { font: 15px/1.55 Inter, "Liberation Sans", Arial, sans-serif; color: var(--ink);
       background: white; max-width: 66rem; margin: 2.5rem auto; padding: 0 1.25rem }
h1 { font-size: 1.7rem; line-height: 1.2; margin: 0 0 .75rem }
h2 { font-size: 1.15rem; margin: 2.75rem 0 1rem; padding-bottom: .3rem;
     border-bottom: 1px solid var(--line) }
a { color: var(--accent) }
nav { display: flex; flex-wrap: wrap; gap: .25rem 1.25rem; font-size: .9rem }
img { display: block; max-width: 100%; height: auto }
figure { margin: 0 0 2.25rem } figcaption { margin-top: .5rem; color: var(--muted); font-size: .9rem }
figcaption b { color: var(--ink) }
code, pre { font: .85em/1.5 "JetBrains Mono", "Liberation Mono", monospace }
.table { overflow-x: auto; margin: 1rem 0 }
table { border-collapse: collapse; font-size: .9rem; font-variant-numeric: tabular-nums }
td, th { padding: .3rem 1.25rem .3rem 0; border-bottom: 1px solid var(--line); text-align: left;
         vertical-align: top }
th { color: var(--muted); font-weight: 600 }
summary { cursor: pointer; color: var(--accent) }
pre { white-space: pre-wrap; overflow-wrap: anywhere }
@media print { nav { display: none } figure { break-inside: avoid } body { margin: 0 auto } }
"""


@dataclass(frozen=True)
class Drawn:
    """A figure of a page, with the name that draws it again, what it shows and its options.

    Parameters
    ----------
    figure : Figure
        The matplotlib figure.
    name : str
        Name that draws the figure again.
    shows : str
        Sentence that says what the figure shows, its caption.
    options : Mapping[str, Any]
        Options the figure was drawn with, by name.
    """

    figure: Figure
    name: str
    shows: str
    options: Mapping[str, Any]


@dataclass(frozen=True)
class Folded:
    """A part the reader opens when needed.

    Parameters
    ----------
    title : str
        Text of the line that opens the part.
    part : Part
        Content shown once opened.
    """

    title: str
    part: Part


Part = str | Figure | Drawn | pd.DataFrame | dict | Folded
"""What a section holds: a text, a figure with or without its caption, a table, names with their values, or one of them folded."""


def write_page(path: Path, title: str, sections: Iterable[tuple[str, Iterable[Any]]]) -> Path:
    """Write a page: its title, the links to its sections, then each one with its parts.

    Parameters
    ----------
    path : Path
        HTML file to write. Its parent folder is created. Set in `figures.report.report` or
        `pipeline.overview.overview`.
    title : str
        Title of the page. From `pipeline.overview._prepared` or set in `figures.report.report`.
    sections : Iterable[tuple[str, Iterable[Any]]]
        Pairs (heading, parts). A section without parts is left out. Set in `figures.report.report`
        or `pipeline.overview.overview`.

    Returns
    -------
    Path
        Path of the written page.
    """
    links, body, number = [], [], 0
    for heading, parts in sections:
        shown = []
        for part in parts:
            number += isinstance(part, Drawn)
            shown.append(_html(part, number))
        if shown:
            links.append(f'<a href="#s{len(links)}">{escape(heading)}</a>')
            body += [f'<h2 id="s{len(links) - 1}">{escape(heading)}</h2>', *shown]
    head = (
        '<meta charset="utf-8"><meta name="viewport" content="width=device-width">'
        f"<title>{escape(title)}</title><style>{STYLE}</style>"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "\n".join(
        [
            "<!doctype html>",
            f'<html lang="en"><head>{head}</head><body>',
            f"<h1>{escape(title)}</h1>",
            f"<nav>{''.join(links)}</nav>",
            *body,
            "</body></html>",
        ]
    )
    return atomic_write_text(path, text)


def _image(figure: Figure, shows: str = "") -> str:
    """Encode a figure as an HTML image held in the page.

    Parameters
    ----------
    figure : Figure
        Figure to save as PNG at its screen resolution. Set in `figures.page.write_page`.
    shows : str, optional
        Alternative text of the image. Set in `figures.page.write_page`.

    Returns
    -------
    str
        The `img` element.
    """
    held = io.BytesIO()
    figure.savefig(held, dpi=style_of(figure).screen_dpi, format="png")
    image = base64.b64encode(held.getvalue()).decode("ascii")
    return f'<img alt="{escape(shows)}" src="data:image/png;base64,{image}">'


def _html(part: Part, number: int) -> str:
    """Write one part of a section as HTML.

    Parameters
    ----------
    part : Part
        Text, figure, table, dict or folded part. Set in `figures.page.write_page`.
    number : int
        Number of the last captioned figure. Set in `figures.page.write_page`.

    Returns
    -------
    str
        HTML of the part.
    """
    if isinstance(part, Folded):
        inside = _html(part.part, number)
        return f"<details><summary>{escape(part.title)}</summary>{inside}</details>"
    if isinstance(part, Drawn):
        given = "".join(f", {key} = {value}" for key, value in part.options.items())
        return (
            f"<figure>{_image(part.figure, part.shows)}"
            f"<figcaption><b>Figure {number}.</b> {escape(part.shows)} "
            f"<code>{escape(part.name + given)}</code></figcaption></figure>"
        )
    if isinstance(part, Figure):
        return f"<figure>{_image(part)}</figure>"
    if isinstance(part, pd.DataFrame):
        table = part.to_html(index=False, border=0, na_rep="", float_format="{:.4g}".format)
        return f'<div class="table">{table}</div>'
    if isinstance(part, dict):
        rows = (
            f"<tr><th>{escape(str(k))}</th><td>{escape(str(v))}</td></tr>" for k, v in part.items()
        )
        return f'<div class="table"><table>{"".join(rows)}</table></div>'
    return f"<p>{escape(part)}</p>" if "\n" not in part else f"<pre>{escape(part)}</pre>"
