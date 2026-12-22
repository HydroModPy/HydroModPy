"""How a run written by an older HydroModPy reads today, and which of its numbers are known wrong.

`changes.toml` holds one entry per change of a name, a unit or a sign, with the format that brought
it. A reader asks for a name of today: `stored` walks the entries back to the format of the run and
gives the name on disk and the factor to apply. `current` goes the other way, so a user may ask for
the old name. A run is converted while it is read, in memory, and never rewritten.

A run of a newer format is refused: this version cannot know what changed after it.
"""

from __future__ import annotations

import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Literal

import numpy as np

from hydromodpy.errors import StoreError
from hydromodpy.store import FORMAT

Document = Literal["field", "table", "column", "key"]


@dataclass(frozen=True)
class Conversion:
    """One change of a name, a unit or a sign."""

    format: int  # the format that brought it
    document: Document
    old: str
    new: str | None = None  # None: the name went away
    factor: float = 1.0
    function: str | None = None
    note: str = ""


@dataclass(frozen=True)
class Defect:
    """A bug that wrote wrong numbers, and the versions that carry it."""

    since: str
    until: str
    variables: tuple[str, ...]
    what: str


@dataclass(frozen=True)
class Stored:
    """Where a name of today sits in an older run, and how its values become the ones of today."""

    name: str
    factor: float = 1.0
    functions: tuple[str, ...] = ()

    def converted(self, values: np.ndarray) -> np.ndarray:
        """The values as today's format gives them."""
        for name in self.functions:
            values = FUNCTIONS[name](values)
        return values if self.factor == 1.0 else values * self.factor


@dataclass(frozen=True)
class Changes:
    """The entries of `changes.toml`, for the format this version writes."""

    format: int = FORMAT
    conversions: tuple[Conversion, ...] = ()
    defects: tuple[Defect, ...] = ()

    def check(self, written: int, where: Path) -> None:
        """Refuse a run of a format this version does not know."""
        if written > self.format:
            raise StoreError(
                f"{where} has format {written} and this HydroModPy reads up to {self.format}, "
                "install the version its provenance.json names, or a later one",
                code="E824",
            )

    def current(self, document: Document, name: str) -> str:
        """The name of today for a name of any format, itself when it never changed."""
        for change in sorted(self.conversions, key=lambda c: c.format):
            if change.document == document and change.old == name and change.new:
                name = change.new
        return name

    def stored(self, document: Document, name: str, written: int) -> Stored:
        """The name of today as a run of the format `written` keeps it."""
        factor, functions = 1.0, []
        for change in sorted(self.conversions, key=lambda c: -c.format):
            if change.format > written and change.document == document and change.new == name:
                name = change.old
                factor *= change.factor
                functions.insert(0, change.function) if change.function else None
        return Stored(name, factor, tuple(functions))

    def defects_of(self, version: str, variable: str | None = None) -> list[Defect]:
        """The known defects of a version, on one variable or on any."""
        from packaging.version import Version

        at = Version(version)
        return [
            d
            for d in self.defects
            if Version(d.since) <= at <= Version(d.until)
            and (variable is None or variable in d.variables)
        ]


def read_changes(path: Path) -> Changes:
    """The entries of a changes file."""
    document = tomllib.loads(path.read_text(encoding="utf-8"))
    return Changes(
        conversions=tuple(Conversion(**row) for row in document.get("conversion", ())),
        defects=tuple(
            Defect(**{**row, "variables": tuple(row["variables"])})
            for row in document.get("defect", ())
        ),
    )


@cache
def changes() -> Changes:
    """The entries of the installed HydroModPy."""
    return read_changes(Path(__file__).resolve().parents[1] / "changes.toml")


FUNCTIONS: Mapping[str, Callable[[np.ndarray], np.ndarray]] = {}
"""Conversions a factor does not say, by the name an entry gives."""
