"""`hmp-cli`: the commands of `hmp`, read from the parser the command line builds."""

from __future__ import annotations

import argparse

import tables
from docutils import nodes
from sphinx.util.docutils import SphinxDirective

from hydromodpy.api.verbs import VERBS
from hydromodpy.cli.main import parser

COMMON = ("output", "bounds")
"""The option groups many verbs share: printed once."""


def _option(action: argparse.Action) -> tuple:
    if not action.option_strings:
        name = action.dest
    else:
        name = ", ".join(action.option_strings)
        if action.nargs != 0:
            shown = action.metavar or action.dest.upper()
            if isinstance(shown, str):  # a tuple names each value, --period FIRST LAST
                shown = [shown] * (action.nargs if isinstance(action.nargs, int) else 1)
            name += " " + " ".join(shown)
    text = (action.help or "").replace("%(default)s", str(action.default))
    if action.choices:
        text += f" One of {', '.join(map(str, action.choices))}."
    return tables.code(name), text.strip()


def _rows(actions) -> nodes.table:
    return tables.table(("Argument", "Meaning"), [_option(a) for a in actions], (34, 66))


class CliDirective(SphinxDirective):
    """```{hmp-cli}: one section per verb, then the options the verbs share."""

    def run(self) -> list[nodes.Node]:
        self.env.note_reread()  # read from the code, which Sphinx does not watch
        top = parser(VERBS)
        verbs = next(a for a in top._actions if isinstance(a, argparse._SubParsersAction))
        out: list[nodes.Node] = []
        shared: dict[str, dict[str, argparse.Action]] = {name: {} for name in COMMON}
        for name, command in verbs.choices.items():
            part = tables.section(f"hmp {name}", f"hmp-{name}")
            text = command.description or ""
            for block in text.split("\n\n"):
                if block.startswith((" ", "\t")):
                    part += nodes.literal_block(block, block)
                else:
                    part += tables.paragraph(" ".join(block.split()))
            own = []
            for group in command._action_groups:
                for action in group._group_actions:
                    if group.title in COMMON:
                        shared[group.title][action.dest] = action
                    elif action.dest != "help":
                        own.append(action)
            if own:
                part += _rows(own)
            out.append(part)
        for title, actions in shared.items():
            part = tables.section(f"Options: {title}", f"hmp-options-{title}")
            which = (
                "Every verb has them."
                if title == "output"
                else "A verb that reads or computes has them."
            )
            part += tables.paragraph(which)
            part += _rows(actions.values())
            out.append(part)
        return out


def setup(app):
    app.add_directive("hmp-cli", CliDirective)
    return {"parallel_read_safe": True, "parallel_write_safe": True}
