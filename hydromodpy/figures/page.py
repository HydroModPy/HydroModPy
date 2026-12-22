"""One HTML page that holds its figures and its tables, so it is sent as one file and opens anywhere.

The page has no script and loads nothing from the web.
"""

from __future__ import annotations

import base64
import io
from collections.abc import Iterable
from html import escape
from pathlib import Path
from typing import Any

import pandas as pd
from matplotlib.figure import Figure

from hydromodpy.io import atomic_write_text

SCREEN_DPI = 150
"""Resolution of a figure in a page. The file of a figure for print is `request.write`."""

STYLE = """
body { font: 15px/1.5 sans-serif; color: #222; max-width: 60rem; margin: 2rem auto; padding: 0 1rem }
h1 { font-size: 1.5rem } h2 { font-size: 1.15rem; margin-top: 2rem; border-bottom: 1px solid #ccc }
img { max-width: 100%; height: auto } figure { margin: 1rem 0 } figcaption { color: #666 }
table { border-collapse: collapse; margin: 1rem 0; font-size: .9rem }
td, th { padding: .2rem .8rem .2rem 0; border-bottom: 1px solid #eee; text-align: left }
pre { white-space: pre-wrap }
"""

Part = str | Figure | pd.DataFrame | dict
"""What a section holds: a text, a figure, a table, or names with their values."""


def write_page(path: Path, title: str, sections: Iterable[tuple[str, Iterable[Any]]]) -> Path:
    """Write a page: its title, then each section with its heading and its parts."""
    body = [f"<h1>{escape(title)}</h1>"]
    for heading, parts in sections:
        shown = [_html(part) for part in parts]
        if shown:
            body += [f"<h2>{escape(heading)}</h2>", *shown]
    head = f'<meta charset="utf-8"><title>{escape(title)}</title><style>{STYLE}</style>'
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "\n".join(
        ["<!doctype html>", f"<html><head>{head}</head><body>", *body, "</body></html>"]
    )
    return atomic_write_text(path, text)


def _html(part: Part) -> str:
    if isinstance(part, Figure):
        held = io.BytesIO()
        part.savefig(held, dpi=SCREEN_DPI, format="png")
        image = base64.b64encode(held.getvalue()).decode("ascii")
        return f'<figure><img alt="" src="data:image/png;base64,{image}"></figure>'
    if isinstance(part, pd.DataFrame):
        return part.to_html(index=False, border=0, na_rep="", float_format="{:.4g}".format)
    if isinstance(part, dict):
        rows = (
            f"<tr><th>{escape(str(k))}</th><td>{escape(str(v))}</td></tr>" for k, v in part.items()
        )
        return f"<table>{''.join(rows)}</table>"
    return f"<p>{escape(part)}</p>" if "\n" not in part else f"<pre>{escape(part)}</pre>"
