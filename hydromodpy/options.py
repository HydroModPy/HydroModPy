"""The base of the options classes: one table of a project file, or the same arguments in a script.

A class inherits `Options` and declares its keys. Two class attributes say what a TOML reader
has to know to read a table and to lay a later file over an earlier one:

- `shorthand` is the key a bare value fills, so `K = "5e-5 m/s"` reads as `K = { value = "5e-5 m/s" }`.
  A class with several short forms overrides `expand`, and `short_form` is their JSON schema.
- `choices` lists the ways of the table that exclude each other, each with the keys only it
  reads: `({"value": (), "map": ("unit", "mean")},)`. Two ways in one table are refused. In a
  later file, a way replaces the one of the earlier file and leaves the other keys alone.
- `ties` lists what a key asks of the others: `(needs("outlet", "buffer"), rises("start", "end"))`.

What a tie cannot say is a Pydantic validator, whose docstring is the sentence of the rule. The
ties, the choices and these sentences are the rules a reader sees, see `rules_of`.

A key has a level, the reader it is for. `Field` makes a key every study may write, `expert` a
choice of method whose default holds most of the time, `dev` a number inside an algorithm:

    outlet: tuple[float, float] | None = Field(None, description="...")
    initial_abstraction: float = expert(0.2, ge=0, description="...")
    lloyd_cap: int = dev(25, ge=1, description="...")

The level is a word for the documentation and for `hmp explain`. It changes no check.
"""

from __future__ import annotations

import json
import re
import types
from dataclasses import dataclass
from typing import Annotated, Any, ClassVar, Literal, Self, Union, get_args, get_origin

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    GetJsonSchemaHandler,
    model_validator,
)
from pydantic.fields import FieldInfo

DEVICES = frozenset(
    ["CON", "PRN", "AUX", "NUL", *(f"{port}{n}" for port in ("COM", "LPT") for n in range(1, 10))]
)
"""Names Windows keeps for its devices, with any extension."""


def folder_name(value: str) -> str:
    """A name a folder may have on every system: letters, digits, `_ . -`, none of them at a bad end."""
    if not re.fullmatch(r"[A-Za-z0-9]([A-Za-z0-9_.-]*[A-Za-z0-9_-])?", value):
        raise ValueError(
            f"{value!r} is not a folder name, keep letters, digits, _ . -, with a letter or a digit "
            "first and no dot last"
        )
    if value.split(".")[0].upper() in DEVICES:
        raise ValueError(f"{value!r} is a device on Windows, no folder can have this name")
    return value


FolderName = Annotated[str, AfterValidator(folder_name)]
"""The name of a run, a site or a transport, which names folders and files."""

BOUNDS = {"gt": "exclusiveMinimum", "ge": "minimum", "lt": "exclusiveMaximum", "le": "maximum"}
"""The word of the JSON schema for each bound of a field."""


# -- the level of a key -----------------------------------------------------------------------

LEVELS = {
    "user": "A choice of the study: the place, the data, the aquifer, what is written.",
    "expert": "A choice of method. The default holds most of the time, change it with a reason.",
    "dev": "A number inside an algorithm. Change it when you know the code that reads it.",
}
"""Who a key is for, from the first page a reader opens to the last one."""


def expert(default: Any = ..., *, unset: str = "", unit: str = "", **field: Any) -> Any:
    """A `Field` of the level "expert". `unset` says in words what an unset key does."""
    return _leveled("expert", default, unset, unit, field)


def dev(default: Any = ..., *, unset: str = "", unit: str = "", **field: Any) -> Any:
    """A `Field` of the level "dev"."""
    return _leveled("dev", default, unset, unit, field)


def user(default: Any = ..., *, unset: str = "", unit: str = "", **field: Any) -> Any:
    """A `Field` of the level "user" that says its unit or what it does when it is unset."""
    return _leveled("user", default, unset, unit, field)


def _leveled(level: str, default: Any, unset: str, unit: str, field: dict[str, Any]) -> Any:
    """`words` holds other names a reader may search the key by, the one of MODFLOW for instance."""
    words = {"level": level, "unset": unset, "unit": unit, "words": field.pop("words", "")}
    return Field(default, json_schema_extra={k: v for k, v in words.items() if v}, **field)


def word_of(field: FieldInfo, word: str) -> str:
    """The `level`, the `unit` or the `unset` text a key was declared with, "" when it has none."""
    extra = field.json_schema_extra
    said = extra.get(word, "") if isinstance(extra, dict) else ""
    return str(said) or ("user" if word == "level" else "")


# -- what a key asks of the others ------------------------------------------------------------

Term = str | tuple[str, Any]
"""A key that is written, or a key with its value: `"streams"`, `("engine", "voronoi")`. Several
values are a tuple: `("engine", ("triangle", "voronoi"))`."""


def _is_there(value: Any) -> bool:
    return value is not None and value is not False and value != [] and value != {}


def _holds(options: BaseModel, term: Term) -> bool:
    """Whether a term is true. A default counts: a key with a default is there."""
    if isinstance(term, str):
        return _is_there(getattr(options, term))
    wanted = term[1] if isinstance(term[1], tuple) else (term[1],)
    return getattr(options, term[0]) in wanted


def _said(term: Term) -> str:
    """`streams`, or `engine = "triangle" or "voronoi"`."""
    if isinstance(term, str):
        return term
    wanted = term[1] if isinstance(term[1], tuple) else (term[1],)
    return f"{term[0]} = {' or '.join(json.dumps(v) for v in wanted)}"


@dataclass(frozen=True)
class Tie:
    """One tie between keys of the same table, read by the check, the docs and the JSON schema."""

    kind: str  # "all", "one", "none", "rises" or "rises or equal"
    subject: Term | None  # the key that asks, None when the table itself does
    others: tuple[Term, ...]
    why: str = ""

    @property
    def keys(self) -> tuple[str, ...]:
        terms = (*(() if self.subject is None else (self.subject,)), *self.others)
        return tuple(dict.fromkeys(t if isinstance(t, str) else t[0] for t in terms))

    @property
    def text(self) -> str:
        """The rule as a sentence, without its full stop."""
        if self.kind.startswith("rises"):
            sign = " < " if self.kind == "rises" else " <= "
            return f"{sign.join(_said(t) for t in self.others)}{self.reason}"
        joined = (" and " if self.kind == "all" else " or ").join(_said(t) for t in self.others)
        subject = "this table" if self.subject is None else _said(self.subject)
        verb = "does not go with" if self.kind == "none" else "needs"
        return f"{subject} {verb} {joined}{self.reason}"

    @property
    def reason(self) -> str:
        return f", {self.why}" if self.why else ""

    def broken_by(self, options: BaseModel) -> bool:
        if self.kind.startswith("rises"):
            given = [getattr(options, str(key)) for key in self.others]
            given = [value for value in given if value is not None]
            pairs = zip(given, given[1:], strict=False)
            if self.kind == "rises":
                return any(low >= high for low, high in pairs)
            return any(low > high for low, high in pairs)
        subject = self.subject
        if isinstance(subject, str) and subject not in options.model_fields_set:
            return False  # a default asks nothing
        if subject is not None and not _holds(options, subject):
            return False
        found = [_holds(options, term) for term in self.others]
        return {"all": not all(found), "one": not any(found), "none": any(found)}[self.kind]


def needs(subject: Term, *others: Term, why: str = "") -> Tie:
    """A written key is read only with every one of the others: `needs("breach", ("conditioning",
    "capped_breach"))`."""
    return Tie("all", subject, others, why)


def needs_one(subject: Term | None, *others: Term, why: str = "") -> Tie:
    """A written key, or the table itself when `subject` is None, needs at least one of the others."""
    return Tie("one", subject, others, why)


def refuses(subject: Term, *others: Term, why: str = "") -> Tie:
    """A written key cannot stand beside any of the others: `refuses("rivers", ("engine", "regular"))`."""
    return Tie("none", subject, others, why)


def rises(*keys: str, equal: bool = False, why: str = "") -> Tie:
    """The values of the keys go up in this order, strictly unless `equal`. An unset key is skipped."""
    return Tie("rises or equal" if equal else "rises", None, keys, why)


class Options(BaseModel):
    """A table of options: an unknown key is refused, and so are two ways to say one thing."""

    model_config = ConfigDict(extra="forbid")

    shorthand: ClassVar[str | None] = None
    short_form: ClassVar[dict[str, Any] | None] = None
    choices: ClassVar[tuple[dict[str, tuple[str, ...]], ...]] = ()
    ties: ClassVar[tuple[Tie, ...]] = ()

    @classmethod
    def expand(cls, value: Any) -> Any:
        """The table a short form stands for. A table or an instance goes through as it is."""
        if cls.shorthand is None or isinstance(value, dict | BaseModel):
            return value
        return {cls.shorthand: value}

    @classmethod
    def ways(cls) -> list[dict[str, tuple[str, ...]]]:
        """The exclusive ways of the class and of the classes it gathers by inheritance."""
        return [way for base in cls.__mro__ for way in vars(base).get("choices", ())]

    @model_validator(mode="before")
    @classmethod
    def _read_the_table(cls, value: Any) -> Any:
        value = cls.expand(value)
        if isinstance(value, dict):
            for ways in cls.ways():
                written = [way for way in ways if value.get(way) is not None]
                if len(written) > 1:
                    raise ValueError(f"{' and '.join(written)} say the same thing, keep one")
                if written:
                    kept = ways[written[0]]
                    for way, keys in ways.items():
                        lost = [k for k in keys if k not in kept and value.get(k) is not None]
                        if way != written[0] and lost:
                            raise ValueError(f"{lost[0]} goes with {way}, not with {written[0]}")
        return value

    @classmethod
    def every_tie(cls) -> list[Tie]:
        """The ties of the class and of the classes it gathers by inheritance."""
        return [tie for base in cls.__mro__ for tie in vars(base).get("ties", ())]

    @model_validator(mode="after")
    def _check_the_ties(self) -> Self:
        """Every tie of the table holds."""
        if broken := [tie.text for tie in self.every_tie() if tie.broken_by(self)]:
            raise ValueError("; ".join(broken))
        return self

    @classmethod
    def __get_pydantic_json_schema__(cls, core: Any, handler: GetJsonSchemaHandler) -> dict:
        """The schema of the class, with its short form and the bounds Pydantic leaves out."""
        schema = handler(core)
        table = handler.resolve_ref_schema(schema)
        written = table.get("properties", {})
        for name, field in cls.model_fields.items():
            ways = _alternatives(written.get(name, {}))
            if len(ways) > 1:
                written[name]["anyOf"] = ways
            for way in ways:
                if way.get("type") in ("number", "integer"):
                    for bound in field.metadata:
                        for key, word in BOUNDS.items():
                            if getattr(bound, key, None) is not None:
                                way.setdefault(word, getattr(bound, key))
        asked = [rule for tie in cls.every_tie() if (rule := _schema_of(tie, cls)) is not None]
        if asked and "anyOf" not in table:
            table["allOf"] = asked
        short = cls.short_form
        if short is None and cls.shorthand in written:
            short = {k: v for k, v in written[cls.shorthand].items() if k not in TEXTS}
        if short is not None and "anyOf" not in table:
            kept = {k: table.pop(k) for k in TEXTS if k in table}
            whole = dict(table)
            table.clear()
            table.update(kept, anyOf=[whole, short])
        return schema


def _schema_of(tie: Tie, cls: type[Options]) -> dict | None:
    """A tie in the words of the JSON schema, None for an order of values, which it cannot say."""
    if tie.kind.startswith("rises"):
        return None

    def there(term: Term, *, asked: bool) -> dict:
        """The schema of a term that holds. A default that holds need not be written."""
        key = term if isinstance(term, str) else term[0]
        if isinstance(term, str):
            schema: dict = {"properties": {key: {"not": {"enum": [None, False]}}}}
        else:
            wanted = term[1] if isinstance(term[1], tuple) else (term[1],)
            schema = {"properties": {key: {"enum": list(wanted)}}}
        field = cls.model_fields[key]
        default = None if field.is_required() else field.get_default(call_default_factory=True)
        free = _is_there(default) if isinstance(term, str) else default in wanted
        return schema if asked and free else schema | {"required": [key]}

    met = [there(term, asked=True) for term in tie.others]
    if tie.kind == "none":
        then: dict = {"not": {"anyOf": met}}
    else:
        then = {"anyOf" if tie.kind == "one" else "allOf": met}
    return then if tie.subject is None else {"if": there(tie.subject, asked=False), "then": then}


class Numbers(Options):
    """A table of numbers read by one algorithm, each with a default: `lines: LineNumbers = LineNumbers()`.

    It never changes once made, so a function may take it as the default of an argument.
    """

    model_config = ConfigDict(frozen=True, allow_inf_nan=False)


@dataclass(frozen=True)
class Rule:
    """A rule of a table as a reader sees it: the keys it speaks of, and its sentence."""

    keys: tuple[str, ...]
    text: str


def rules_of(cls: type[Options]) -> list[Rule]:
    """The rules between the keys of a table: its choices, its ties, the docstrings of its validators."""
    found = []
    for ways in cls.ways():
        found.append(Rule(tuple(ways), f"write at most one of {', '.join(ways)}"))
        for way, keys in ways.items():
            alone = [k for k in keys if sum(k in other for other in ways.values()) == 1]
            if alone:
                verb = "is" if len(alone) == 1 else "are"
                found.append(Rule(tuple(alone), f"{', '.join(alone)} {verb} read only with {way}"))
    return found + [Rule(tie.keys, tie.text) for tie in cls.every_tie()] + _written_rules(cls)


def _written_rules(cls: type[Options]) -> list[Rule]:
    """The rules a validator holds, told by its docstring."""
    found = []
    checks = cls.__pydantic_decorators__
    for name, check in [*checks.model_validators.items(), *checks.field_validators.items()]:
        said = getattr(check.func, "__doc__", None)
        if (
            name not in ("_read_the_table", "_check_the_ties")
            and check.info.mode == "after"
            and said
        ):
            keys = getattr(check.info, "fields", ())
            found.append(Rule(tuple(keys), " ".join(said.split()).rstrip(".")))
    return found


def rules_under(cls: type[Options]) -> dict[str, list[str]]:
    """The same rules said from each key, for a page or a command that shows the keys one by one.

    A rule that names no key stands under "".
    """
    said: dict[str, list[str]] = {}

    def add(key: str, text: str) -> None:
        said.setdefault(key, []).append(text)

    for ways in cls.ways():
        for way, keys in ways.items():
            if others := [_quoted(other) for other in ways if other != way]:
                add(way, f"instead of {' or '.join(others)}")
            for key in keys:
                if sum(key in other for other in ways.values()) == 1:
                    add(key, f"read only with {_quoted(way)}")
    refused: dict[Term, list[str]] = {}
    for tie in cls.every_tie():
        if tie.kind.startswith("rises"):
            for key in tie.keys:
                add(key, tie.text)
            continue
        if tie.subject is None:
            add("", tie.text)
            continue
        joined = (" and " if tie.kind == "all" else " or ").join(map(_quoted, tie.others))
        verb = "does not go with" if tie.kind == "none" else "needs"
        plain = isinstance(tie.subject, str)
        start = "" if plain else f"{_quoted(tie.subject)} "
        add(tie.keys[0], f"{start}{verb} {joined}{tie.reason}")
        if tie.kind == "none":
            for other in tie.others:
                refused.setdefault(other, []).append(_quoted(tie.subject))
    for other, subjects in refused.items():
        plain = isinstance(other, str)
        start = "" if plain else f"{_quoted(other)} "
        add(other if plain else other[0], f"{start}does not go with {' or '.join(subjects)}")
    for rule in _written_rules(cls):
        for key in rule.keys or ("",):
            add(key, rule.text)
    return said


def _quoted(term: Term) -> str:
    return f"`{_said(term)}`"


TEXTS = ("title", "description", "default")
"""The words of a JSON schema that say what a value is for, and not what it may be."""


def _alternatives(schema: dict) -> list[dict]:
    """The members of a union, at any depth, or the schema itself."""
    if "anyOf" not in schema:
        return [schema]
    return [way for member in schema["anyOf"] for way in _alternatives(member)]


def members_of(annotation: Any) -> list[Any]:
    """The types of a union, the metadata of `Annotated` and None left out."""
    if get_origin(annotation) is Annotated:
        return members_of(get_args(annotation)[0])
    if get_origin(annotation) in (Union, types.UnionType):
        return [m for part in get_args(annotation) for m in members_of(part)]
    return [] if annotation is type(None) else [annotation]


def _picks(cls: type[Options], table: dict) -> bool:
    """Whether every key of the class with a fixed value has this value in the table."""
    for key, field in cls.model_fields.items():
        if get_origin(field.annotation) is Literal and len(get_args(field.annotation)) == 1:
            if table.get(key, field.default) != get_args(field.annotation)[0]:
                return False
    return True


def classes_of(annotation: Any) -> list[type[Options]]:
    """Every options class a field of this annotation may hold."""
    return [m for m in members_of(annotation) if isinstance(m, type) and issubclass(m, Options)]


def class_of(annotation: Any, table: Any) -> type[Options] | None:
    """The options class that reads `table` under a field of this annotation, None for a plain value.

    In a union, the class is the one whose fixed keys (`name = "modflow6"`) agree with the table.
    """
    classes = classes_of(annotation)
    if len(classes) > 1 and isinstance(table, dict):
        classes = [c for c in classes if _picks(c, table)] or classes
    return classes[0] if classes else None


def entry_annotation(annotation: Any, container: type) -> Any | None:
    """The annotation of one entry of a `dict[str, X]` or a `list[X]` field, None for another field."""
    for member in members_of(annotation):
        if get_origin(member) is container:
            return get_args(member)[-1]
    return None


def reads_path(annotation: Any, text: str) -> bool:
    """Whether a field takes `text` as a path, and not as one of its fixed words."""
    from pathlib import Path

    members = members_of(annotation)
    words = [word for m in members if get_origin(m) is Literal for word in get_args(m)]
    return text not in words and any(isinstance(m, type) and issubclass(m, Path) for m in members)


def reads_text(annotation: Any) -> bool:
    """Whether a field takes a text and nothing else."""
    return bool(members := members_of(annotation)) and all(m is str for m in members)


def description_of(field: FieldInfo) -> str:
    """What a field is, in words. A field with one word only is the one that picks its table."""
    if field.description:
        return field.description
    annotation = field.annotation
    fixed = get_origin(annotation) is Literal and len(get_args(annotation)) == 1
    return "The word that picks this kind of table." if fixed else ""


def field_at(annotation: Any, keys: tuple[str, ...], tables: Any = None) -> FieldInfo | None:
    """The field a dotted key names under a class, None when no class knows it.

    `tables` holds what is written there, to pick the class of a union. A key only another class
    of the union has is found there: `solver.headtol` is a key of MODFLOW-NWT.
    """
    found = None
    for key in keys:
        entry = entry_annotation(annotation, list)
        if entry is not None:  # an entry of a list is read like the table it is
            annotation, tables = entry, None
        entry = entry_annotation(annotation, dict)
        if entry is not None:
            found = FieldInfo(annotation=entry)
        else:
            first = class_of(annotation, tables)
            known = [c for c in (first, *classes_of(annotation)) if c and key in c.model_fields]
            if not known:
                return None
            found = known[0].model_fields[key]
        annotation = found.annotation
        tables = tables.get(key) if isinstance(tables, dict) else None
    return found
