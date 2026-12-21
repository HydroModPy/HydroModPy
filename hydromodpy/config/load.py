"""Read a project file: TOML, overlays on top, then `--set` values, then the schema.

A later file overrides an earlier one key by key (tables merge, other values replace).
`--set flow.param.K.field.value=2e-4` reads the right side as a TOML value, and as text
when it does not parse.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

from pydantic import BaseModel, ValidationError

from hydromodpy.config.check import check
from hydromodpy.config.schema import project_class
from hydromodpy.errors import ConfigError


def merge(base: dict, top: dict) -> dict:
    """`top` over `base`, tables merged key by key."""
    out = dict(base)
    for key, value in top.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = merge(out[key], value)
        else:
            out[key] = value
    return out


def set_value(doc: dict, assignment: str) -> dict:
    """Apply one `a.b.c=value` to a TOML document, returning a new one."""
    if "=" not in assignment:
        raise ConfigError(f"--set {assignment!r} has no '=', write key.path=value", code="E101")
    path, text = assignment.split("=", 1)
    try:
        value = tomllib.loads(f"v = {text.strip()}")["v"]
    except tomllib.TOMLDecodeError:
        value = text.strip()
    keys = [k.strip() for k in path.split(".")]
    if not all(keys):
        raise ConfigError(
            f"--set {assignment!r} has an empty key, write key.path=value", code="E101"
        )
    top: dict = value
    for key in reversed(keys):
        top = {key: top}
    return merge(doc, top)


def read_toml(path: Path) -> dict:
    """A TOML file as a dict, refused with E101 when it does not parse."""
    try:
        return tomllib.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"no project file at {path}, check the path", code="E102") from None
    except tomllib.TOMLDecodeError as error:
        raise ConfigError(
            f"{path} is not valid TOML ({error}), fix the line it names", code="E101"
        ) from None


def validate(doc: dict) -> BaseModel:
    """The ProjectConfig of a document, refused with E101 and the first error of each key."""
    try:
        return project_class().model_validate(doc)
    except ValidationError as error:
        lines = [f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in error.errors()]
        raise ConfigError("; ".join(lines[:5]) + ", fix the project file", code="E101") from None


def load(path: Path | str, overlays: tuple = (), sets: tuple[str, ...] = ()) -> BaseModel:
    """The ProjectConfig of a project file, its overlays and `--set` values."""
    doc = read_toml(Path(path))
    for overlay in overlays:
        doc = merge(doc, read_toml(Path(overlay)))
    for assignment in sets:
        doc = set_value(doc, assignment)
    return check(validate(doc))
