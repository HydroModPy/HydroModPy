"""What a folder still says of the machine it was written on, and the cleaning of it.

`privacy` lists every absolute path, host, user name, e-mail and secret a folder holds, one
sentence per finding. `clean` rewrites the entries that may change after the seal
(`NEVER_SEALED`) so nothing of the machine is left; the seal still holds. Only text files are
read: the Zarr and Parquet stores are binary, and the seal checks their digests.
"""

from __future__ import annotations

import getpass
import json
import re
from pathlib import Path

from hydromodpy.errors import StoreError
from hydromodpy.io import atomic_write_text, canonical_json
from hydromodpy.platform import host_name
from hydromodpy.runs.folder import NEVER_SEALED, status_of

TEXT_SUFFIXES = frozenset(
    ".json .jsonl .toml .md .txt .csv .tsv .log .cff .yaml .yml .html".split()
)
"""The suffixes read as text by the scan and the cleaning."""

REDACTED_KEYS = frozenset({"host", "hostname", "user", "username", "user_name", "pid"})
"""Keys dropped from a redacted document, at any depth."""

REDACTED_PATH = "<absolute path>"
REDACTED_MAIL = "<e-mail>"
REDACTED_SECRET = "<secret>"

POSIX_PATH = re.compile(r"(?<![\w:/.])/(?:[^\s\"'<>|/]+)(?:/[^\s\"'<>|/]*)*")
"""An absolute POSIX path in a line of text."""

WINDOWS_PATH = re.compile(r"(?<!\w)[A-Za-z]:[\\/][^\s\"'<>|]*")
"""An absolute Windows path in a line of text."""

EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
"""An e-mail address in a line of text."""

SECRET = re.compile(
    r"(?i)\b(password|passwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key)\b"
    r'(\s*[:=]\s*)["\']?(?!<)[^\s"\',}]+'  # a redacted value (<secret>) is no secret
)
"""A `password = ...` style assignment whose value is a secret."""

URL_SECRET = re.compile(r"(\w+://[^\s/:@\"']+:)(?!<)[^\s/@\"']+(?=@)")
"""The password inside an address, `ftp://user:password@host`."""


def privacy(folder: Path | str) -> list[str]:
    """Every absolute path, host, user name, e-mail and secret a folder still holds, one
    sentence per finding, `file:line: what`."""
    folder = Path(folder)
    host, user = host_name(), getpass.getuser()
    found = []
    for path in text_files(folder):
        rel = path.relative_to(folder).as_posix()
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            where = f"{rel}:{number}"
            if POSIX_PATH.search(line) or WINDOWS_PATH.search(line):
                found.append(f"{where}: an absolute path")
            if host and len(host) >= 4 and host in line:
                found.append(f"{where}: the host {host}")
            if user and (f"/home/{user}/" in line or f"/Users/{user}/" in line):
                found.append(f"{where}: the user {user}")
            if any(f'"{key}"' in line for key in REDACTED_KEYS):
                found.append(f"{where}: a host, user or pid key")
            for mail in EMAIL.findall(line):
                found.append(f"{where}: the e-mail {mail}")
            if SECRET.search(line) or URL_SECRET.search(line):
                found.append(f"{where}: a secret")
    return found


def clean(folder: Path | str) -> list[str]:
    """Rewrite the unsealed documents of a folder without host, user, pid, path, e-mail,
    secret, and give the paths rewritten, relative to the folder."""
    folder = Path(folder)
    if (folder / "outcome.json").is_file() and status_of(folder) == "running":
        raise StoreError(
            f"the run {folder.name} is being solved, clean it once it is over", code="E804"
        )
    root = folder.parent.parent if (folder / "outcome.json").is_file() else folder
    rewritten = []
    for top in sorted(folder.iterdir()):
        if top.name not in NEVER_SEALED:
            continue
        targets = [top] if top.is_file() else sorted(p for p in top.rglob("*") if p.is_file())
        for path in targets:
            if path.suffix.lower() not in TEXT_SUFFIXES:
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            cleaned = _redact_document(path, text, root)
            if cleaned != text:
                atomic_write_text(path, cleaned)
                rewritten.append(path.relative_to(folder).as_posix())
    return rewritten


def text_files(folder: Path) -> list[Path]:
    """Every text file of a folder, including those inside the Zarr stores."""
    return [
        p
        for p in sorted(Path(folder).rglob("*"))
        if p.is_file() and p.suffix.lower() in TEXT_SUFFIXES
    ]


def _redact_document(path: Path, text: str, root: Path) -> str:
    """Redact one document: as JSON when it parses, line by line when it is JSON Lines."""
    if path.suffix == ".json":
        try:
            return canonical_json(_redact_value(json.loads(text), root), indent=2) + "\n"
        except ValueError:
            return _redact_text(text, root)
    if path.suffix == ".jsonl":
        out = []
        for line in text.splitlines():
            if not line.strip():
                continue
            try:
                out.append(canonical_json(_redact_value(json.loads(line), root)))
            except ValueError:
                out.append(_redact_text(line, root))
        return "\n".join(out) + "\n"
    return _redact_text(text, root)


def _redact_value(value, root: Path):
    """The same value without the redacted keys and with its strings redacted."""
    if isinstance(value, dict):
        return {k: _redact_value(v, root) for k, v in value.items() if k not in REDACTED_KEYS}
    if isinstance(value, list):
        return [_redact_value(item, root) for item in value]
    if isinstance(value, str):
        return _redact_text(value, root)
    return value


def _redact_text(text: str, root: Path) -> str:
    """One text without host, user, absolute paths (relative to `root` under it), e-mails, secrets."""

    def relative(match: re.Match) -> str:
        candidate = Path(match.group(0))
        try:
            return candidate.resolve().relative_to(root).as_posix()
        except ValueError:
            return REDACTED_PATH

    host, user = host_name(), getpass.getuser()
    if host and len(host) >= 4:
        text = re.sub(rf"\b{re.escape(host)}\b", "<host>", text)
    if user:
        text = re.sub(rf"\b{re.escape(user)}\b", "<user>", text)
    text = URL_SECRET.sub(rf"\1{REDACTED_SECRET}", text)
    text = WINDOWS_PATH.sub(relative, text)
    text = POSIX_PATH.sub(relative, text)
    text = EMAIL.sub(REDACTED_MAIL, text)
    return SECRET.sub(lambda m: f"{m.group(1)}{m.group(2)}{REDACTED_SECRET}", text)
