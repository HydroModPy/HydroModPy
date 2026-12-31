"""The display of a run on a terminal: one line per step done, and below them the ones that run.

`display()` gives the listener that suits the standard error: `Screen` on a terminal, one plain line
per event in a pipe, a job of a cluster or a notebook. `events.py` says what a listener receives.
Rich gives the colours, the width of the terminal, and the live lines that are drawn again in place.
"""

from __future__ import annotations

import os
import sys
import textwrap
import threading
import time
from dataclasses import dataclass

from hydromodpy.call import Event
from hydromodpy.events import Lines, duration, to_stream

# %% constants
BLUE, NAVY, YELLOW = "bold #29ABE2", "bold #2D5F8B", "bold #FFC20E"
"""The colours of the logo: Hydro, Mod, Py."""

LOGO = [  # a line, the column where Mod starts, the one where Py starts
    (r"      __  __          __             __  ____          __  ______    ", 37, 59),
    (r"     / / / /         / /            /  \/   /         / / / __  /    ", 36, 58),
    (r"    / /_/ /_  ______/ /________    /       /___  ____/ / / /_/ /_  __", 35, 57),
    (r"   / __  / / / / __  / ___/ __ \  / /\,-/ / __ \/ __  / / ____/ / / /", 34, 56),
    (r"  / / / / /_/ / /_/ / /  / /_/ / / /   / / /_/ / /_/ / / /   / /_/ / ", 33, 55),
    (r" /_/ /_/\__, /_____/_/   \____/ /_/   /_/\____/_____/ /_/____\__, /  ", 32, 54),
    (r"       /____/   Hydrological Modelling in Python   /_____________/", 13, 51),
]

NAME, BAR = 11, 24  # columns of the name of a step, and of a bar

DRAWN = {
    "done": "✓",
    "failed": "✗",
    "warning": "!",
    "full": "━",
    "empty": "─",
    "turn": "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏",
}
ASCII = {"done": "+", "failed": "x", "warning": "!", "full": "=", "empty": "-", "turn": "|/-\\"}
"""The marks of the display, and the ones of a console that is not in UTF-8."""


# %% printed results
def display(*, plain: bool = False) -> Screen | Lines:
    """The listener that shows a run on the standard error, `plain` for one line per event.

    Parameters
    ----------
    plain : bool, optional
        True to get one line per event even on a terminal. Set in `cli.main.main`.

    Returns
    -------
    Screen | Lines
        `Screen` when the standard error is a terminal and `plain` is False, else `events.Lines`.
    """
    drawn = sys.stderr.isatty() and os.environ.get("TERM") != "dumb"
    return Screen() if drawn and not plain else Lines(to_stream, read=True)


STATUS = {"completed": "bold green", "failed": "bold red", "stopped": "bold yellow"}
"""The colour of the status of a run in the table of its result."""


def print_facts(text: str) -> None:
    """The `name  value` lines of a result: on a terminal, the names dim and the status in colour.

    Parameters
    ----------
    text : str
        Result as lines of `name  value`, the two parted by two spaces. From `cli.main.printed`.
    """
    from rich.console import Console
    from rich.text import Text

    console = Console(markup=False, highlight=False, emoji=False)
    for line in text.splitlines():
        name, space, value = line.partition("  ")
        facts = Text.assemble((name, "dim"), space, (value, STATUS.get(value.strip(), "")))
        console.print(facts, soft_wrap=True)


def print_error(text: str, notes: tuple[str, ...] = ()) -> None:
    """The error that ends a command, in red on a terminal, then where to look.

    Parameters
    ----------
    text : str
        Message of the error that ends the command. Set in `cli.main.main`.
    notes : tuple[str, ...], optional
        Notes of the error, printed dim after it to say where to look. Set in `cli.main.main`.
    """
    from rich.console import Console

    console = Console(stderr=True, markup=False, highlight=False, emoji=False)
    if console.is_terminal:  # cut between two words, and never in a path, so it can be copied
        keep = {"break_long_words": False, "break_on_hyphens": False}
        lines = (textwrap.fill(line, console.width - 1, **keep) for line in text.splitlines())
        text = "\n".join(lines)
    console.print(text, style="bold red", soft_wrap=True)
    for note in notes:
        console.print(note, style="dim", soft_wrap=True)


# %% the live display
@dataclass
class Row:
    """A step that runs.

    Parameters
    ----------
    note : str, optional
        Last note of the step.
    count : Event | None, optional
        Last count event of the step, how far it is, None without one.
    """

    note: str = ""  # its last note
    count: Event | None = None  # how far it is


class Screen:
    """The listener that draws. The live lines exist while a step is open, and only then."""

    def __init__(self) -> None:
        """Open the console of the standard error, with no step and nothing drawn."""
        from rich.console import Console

        # our texts hold brackets, `[model.top]`, which Rich would read as marks of its own
        self.console = Console(stderr=True, markup=False, highlight=False, emoji=False)
        utf = self.console.encoding.startswith("utf") and not self.console.legacy_windows
        self.marks = DRAWN if utf else ASCII
        self.rows: dict[tuple[str, float], Row] = {}  # path and start of a step -> its line
        self.warned: set[str] = set()
        self.live = None
        self.lock = threading.RLock()  # two threads may share a screen, and Rich itself may warn
        self.logo = False  # drawn before the first event, so a refused project shows its error only

    def _draw_logo(self) -> None:
        """The logo, or the name alone on a terminal too narrow for it."""
        from rich.text import Text

        if self.console.width < 70:
            self.console.print("HydroModPy", style=BLUE)
            return
        for line, mod, py in LOGO:
            middle = "dim" if line is LOGO[-1][0] else NAVY
            parts = (line[:mod], BLUE), (line[mod:py], middle), (line[py:], YELLOW)
            self.console.print(Text.assemble(*parts))

    def __call__(self, event: Event) -> bool:
        """Show one event of a run.

        Parameters
        ----------
        event : Event
            Event of a step, of a warning or a title.

        Returns
        -------
        bool
            Always True.
        """
        key = (event.step, event.since)
        with self.lock:
            if self.logo:
                self.logo = False
                self._draw_logo()
            row = self.rows.get(key)
            if event.kind == "start":
                self.rows[key] = Row()
                self._go_live()
            elif event.kind == "warning":
                if event.text not in self.warned:
                    self.warned.add(event.text)
                    self._say(f" {self.marks['warning']} ", event.text, "yellow")
            elif event.kind == "note" and row is None:  # said outside a step: a title
                self._say("\n", event.text, "bold")
            elif event.kind == "note":
                row.note = event.text
            elif event.kind == "count" and row is not None:
                row.count = event
            elif event.kind in ("end", "failed", "stopped"):
                self._close(event, self.rows.pop(key, Row()))
        return True

    def _say(self, start: str, text: str, style: str) -> None:
        """Print a message above the live lines.

        The first line of the text is wrapped to the width of the terminal, the others are printed
        dim.

        Parameters
        ----------
        start : str
            Mark or blank put before the first line.
        text : str
            Message, on one or several lines. From `Event.text`.
        style : str
            Rich style of the first line.
        """
        width = self.console.width - 1
        first, *others = text.splitlines()
        lines = textwrap.fill(first, width, initial_indent=start, subsequent_indent="   ")
        self.console.print(lines, style=style)
        for line in others:
            self.console.print(f"   {line.strip()}", style="dim")

    def _go_live(self) -> None:
        """Start the live lines, unless they are running."""
        from rich.live import Live

        if self.live is None:
            # without the two False, Live replaces sys.stdout and sys.stderr of the whole process
            self.live = Live(
                get_renderable=self._drawn,
                console=self.console,
                refresh_per_second=8,
                transient=True,
                redirect_stdout=False,
                redirect_stderr=False,
            )
            self.live.start()

    def _close(self, event: Event, row: Row) -> None:
        """Leave the line of a step that ended, and stop the live lines after the last one.

        Parameters
        ----------
        event : Event
            Event of kind `end`, `failed` or `stopped` of the step.
        row : Row
            Line of the step, removed from the live rows. Set in `screen.Screen.__call__`.
        """
        if self.live is not None and not self.rows:
            self.live.stop()
            self.live = None
        far = row.count.text if row.count else ""
        if event.kind == "end":
            mark, text = (self.marks["done"], "green"), row.note or far
        else:
            mark, text = (self.marks["failed"], "red"), f"{event.kind} {far and 'after ' + far}"
        self.console.print(self._line(mark, event.step, text, _spent(event.since)))

    def _line(self, mark: tuple[str, str], path: str, text: str, times: str, bar: tuple = ()):
        """One line of the display, cut to the width of the terminal.

        Parameters
        ----------
        mark : tuple[str, str]
            Symbol and its Rich style. Set in `screen.Screen._close` or `screen.Screen._drawn`.
        path : str
            Path of the step, its parts joined by `/`. A step inside another is moved right.
        text : str
            Text after the name, cut or padded to the room left. Set in `screen.Screen._close` or
            `screen.Screen._drawn`.
        times : str
            Time spent, with the time left when known, printed dim at the end.
        bar : tuple, optional
            Pieces of the progress bar as (text, style) pairs, empty without a bar. Set in
            `screen.Screen._drawn`.

        Returns
        -------
        Text
            One Rich line that fits the width of the terminal.
        """
        from rich.cells import set_cell_size
        from rich.text import Text

        name = " " * path.count("/") + path.rpartition("/")[2]  # moved right inside another step
        start = [(f" {mark[0]} ", mark[1]), f"{name:<{NAME}} ", *bar]
        # the terminal writes ^C after the last live line: three free columns keep it on that line
        room = self.console.width - 3 - sum(len(p if isinstance(p, str) else p[0]) for p in start)
        return Text.assemble(*start, set_cell_size(text, room - len(times)), (times, "dim"))

    def _drawn(self):
        """The live lines. Rich asks for them from its own thread, eight times a second.

        Returns
        -------
        Group
            One line per running step, with the lines under the bar of a counted step.
        """
        from rich.console import Group

        turn = self.marks["turn"]
        mark = (turn[int(time.monotonic() * 8) % len(turn)], "cyan")
        lines = []
        for (path, since), row in list(self.rows.items()):
            times, far = _spent(since), row.count
            if far is None or not far.total:
                lines.append(self._line(mark, path, row.note or (far.text if far else ""), times))
                continue
            share = min(far.done / far.total, 1.0)
            full = round(BAR * share)
            bar = (self.marks["full"] * full, "cyan"), (self.marks["empty"] * (BAR - full), "dim")
            left = (time.perf_counter() - since) * (1 / share - 1) if share else None
            times += "" if left is None else f", {duration(left)} left"
            lines.append(self._line(mark, path, f" {far.text}", times, bar))
            for under in (far.under or row.note).splitlines():
                lines.append(self._line(("", ""), "", under, ""))
        return Group(*lines)


def _spent(since: float) -> str:
    """Format the time spent since a start.

    Parameters
    ----------
    since : float
        Start time on the performance counter clock, in s. From `Event.since` or set in
        `screen.Screen._drawn`.

    Returns
    -------
    str
        Duration written by `events.duration`.
    """
    return duration(time.perf_counter() - since)
