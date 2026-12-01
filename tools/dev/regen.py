"""``python -m tools.dev regen``: write again every file the code generates and a gate compares.

A change of the code can make a committed file stale: the surface snapshots, the two
JSON Schemas of the documentation, the ``Numbers`` block of the changelog and the
layer-matrix page. Each one has its generator and its gate. This command runs every
generator, so a contributor runs one command instead of finding each file through a
red test. ``--check`` writes nothing and lists the stale files in a few seconds.

A generator may refuse, for example the surface snapshot when a stable key leaves
without its migration row. The refusal is printed and the other files are written.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
from dataclasses import dataclass

from hydromodpy.cli.exit_codes import EXIT_GENERIC, refuse
from tools import changes_changelog, doc_contracts, surface_snapshot
from tools.docs import schema_export

NAME: str = "regen"
HELP: str = "Write again the files that the code generates and the gates compare"
COMMAND = "python -m tools.dev regen"


@dataclass(frozen=True)
class Generated:
    """One generated file or set of files: the paths that are stale, and how to write them.

    ``stale`` returns the repository paths whose committed text differs from what the
    code gives. ``write`` writes them and returns what it refused, empty on success.
    """

    label: str
    stale: Callable[[], list[str]]
    write: Callable[[], list[str]]


def _relative(path) -> str:
    return path.resolve().relative_to(schema_export.REPO_ROOT).as_posix()


def _stale_text(path, text: Callable[[], str]) -> list[str]:
    try:
        committed = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        committed = None
    return [] if committed == text() else [_relative(path)]


def _stale_surfaces() -> list[str]:
    directory = surface_snapshot.SNAPSHOT_DIR
    return [
        _relative(directory / name)
        for name in sorted(surface_snapshot.SURFACES)
        if surface_snapshot.compare(
            surface_snapshot.read_rows(directory / name), surface_snapshot.rows_of(name)
        )
    ]


def _write_with(writer: Callable[[], object]) -> Callable[[], list[str]]:
    def write() -> list[str]:
        writer()
        return []

    return write


def _changelog_text() -> str:
    return changes_changelog.rewrite(changes_changelog.CHANGELOG.read_text(encoding="utf-8"))


def _write_changelog() -> list[str]:
    try:
        text = _changelog_text()
    except ValueError as exc:
        return [f"CHANGELOG.md: {exc}"]
    changes_changelog.CHANGELOG.write_text(text, encoding="utf-8")
    return []


def _stale_changelog() -> list[str]:
    try:
        return _stale_text(changes_changelog.CHANGELOG, _changelog_text)
    except ValueError:
        return [_relative(changes_changelog.CHANGELOG)]


def _layer_page_text() -> str:
    return doc_contracts.render_layer_matrix(doc_contracts.load_layer_matrix())


def _write_layer_page() -> list[str]:
    try:
        doc_contracts.generate_layer_matrix()
    except ValueError as exc:
        return [str(exc)]
    return []


GENERATED: tuple[Generated, ...] = (
    Generated("surface snapshots", _stale_surfaces, surface_snapshot.regenerate),
    Generated(
        "editor JSON Schema",
        lambda: _stale_text(schema_export.SCHEMA_OUTPUT, schema_export.schema_text),
        _write_with(schema_export.export_schema),
    ),
    Generated(
        "run request JSON Schema",
        lambda: _stale_text(schema_export.REQUEST_SCHEMA_OUTPUT, schema_export.request_schema_text),
        _write_with(schema_export.export_request_schema),
    ),
    Generated("Numbers block of the changelog", _stale_changelog, _write_changelog),
    Generated(
        "layer-matrix page",
        lambda: _stale_text(
            doc_contracts.REPO_ROOT / doc_contracts.LAYER_MATRIX_PAGE, _layer_page_text
        ),
        _write_layer_page,
    ),
)
"""Every generated file a gate compares, in the order they are written."""


def stale() -> list[tuple[str, str]]:
    """Return ``(label, path)`` for each committed file the code no longer gives."""
    return [(item.label, path) for item in GENERATED for path in item.stale()]


def regenerate() -> tuple[list[str], list[str]]:
    """Write every stale file. Return the paths written and the refusals."""
    written: list[str] = []
    refused: list[str] = []
    for item in GENERATED:
        paths = item.stale()
        if not paths:
            continue
        refusals = item.write()
        if refusals:
            refused += refusals
        else:
            written += paths
    return written, refused


def register(subparsers) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        NAME,
        help=HELP,
        description=(__doc__ or "").splitlines()[0],
        epilog=f"Example:\n  {COMMAND}\n  {COMMAND} --check",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--check", action="store_true", help="write nothing, list the stale files, exit 1 if any"
    )
    parser.set_defaults(_handler=run)
    return parser


def run(args: argparse.Namespace) -> None:
    if args.check:
        found = stale()
        if found:
            lines = "\n".join(f"  {path}  ({label})" for label, path in found)
            refuse(f"Stale generated files:\n{lines}\nRun {COMMAND} and commit them.", EXIT_GENERIC)
        print("[dev regen] Every generated file follows the code.")
        return
    written, refused = regenerate()
    for path in written:
        print(f"[dev regen] Wrote {path}")
    if refused:
        refuse("Not written:\n  " + "\n  ".join(refused), EXIT_GENERIC)
    if not written:
        print("[dev regen] Every generated file follows the code.")
