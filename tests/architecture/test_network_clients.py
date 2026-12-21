"""Only data/http.py opens the network: no other module imports an HTTP or FTP client."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2] / "hydromodpy"
CLIENTS = {"requests", "urllib.request", "http.client", "ftplib", "httpx", "aiohttp", "paramiko"}
HOME = ROOT / "data" / "http.py"


def imported(path: Path) -> set[str]:
    names = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            names |= {node.module} | {f"{node.module}.{a.name}" for a in node.names}
    return names


@pytest.mark.parametrize("path", sorted(ROOT.rglob("*.py")), ids=lambda p: str(p.relative_to(ROOT)))
def test_no_network_client_outside_http(path):
    if path == HOME:
        return
    assert not (imported(path) & CLIENTS), f"{path} imports a network client, use data/http.py"


def test_http_does_not_trust_the_environment():
    assert "trust_env = False" in HOME.read_text(encoding="utf-8")
