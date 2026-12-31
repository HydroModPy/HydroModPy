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

# %% constants
TEXT_SUFFIXES = frozenset(
    ".json .jsonl .toml .md .txt .csv .tsv .log .cff .yaml .yml .html .py .ipynb".split()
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
    r"(?i)\b((?:\w+[_-])?(?:password|passwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key)"
    r"[\"\']?)"
    # a redacted value (<secret>), an empty one and one read from the environment are no secret
    r"(\s*[:=]\s*)[\"\']?(?!<|os\.|getpass|input\(|(?:null|none|true|false)\b)[^\s\"\',}]+"
)
"""A `password = ...` or `"client_secret": "..."` assignment whose value is a secret."""

HOME = re.compile(r"(?<![\w:/.])/(?:home|Users|mnt|media)/\w|[A-Za-z]:[\\/]+Users[\\/]")
"""The start of a path under the home of someone or on a disk of a machine, even in a script."""

QUERY_SECRET = re.compile(
    r"(?i)([?&][\w-]*(?:key|token|auth|sig|signature|pass|passwd|password|pwd|secret)=)"
    r"(?!<)[^&\s\"']+"
)
"""A key inside the query of an address, `?apikey=...`. It ends at the next `&`."""

URL_SECRET = re.compile(r"(\w+://[^\s/:@\"']+:)(?!<)[^\s/@\"']+(?=@)")
"""The password inside an address, `ftp://user:password@host`."""


# %% a folder
def privacy(folder: Path | str) -> list[str]:
    """List what a folder still says of the machine it was written on.

    That is every absolute path, host, user name, e-mail and secret, one sentence per finding as
    `file:line: what`.

    Parameters
    ----------
    folder : Path | str
        Folder to scan. Set in `api.verbs.privacy`.

    Returns
    -------
    list[str]
        Findings, empty when there are none.
    """
    folder = Path(folder)
    host, user = host_name(), getpass.getuser()
    found = []
    for path in text_files(folder):
        rel = path.relative_to(folder).as_posix()
        text = path.read_text(encoding="utf-8", errors="replace")
        for number, line in enumerate(text.splitlines(), 1):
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
            if names_a_secret(line):
                found.append(f"{where}: a secret")
    return found


def clean(folder: Path | str, *, names: frozenset[str] = NEVER_SEALED) -> list[str]:
    """Remove the traces of the machine from the unsealed documents of a folder.

    Host, user, pid, path, e-mail and secret are taken out.

    Parameters
    ----------
    folder : Path | str
        Folder to rewrite in place. Set in `api.verbs.privacy` or `pipeline.publish._build`.
    names : frozenset[str], optional
        Entries of the folder to rewrite, the ones the seal of a run leaves out by default. Set in
        `pipeline.publish._sessions`.

    Returns
    -------
    list[str]
        Paths rewritten, relative to the folder.

    Raises
    ------
    StoreError
        When the run is being solved.
    """
    folder = Path(folder)
    if (folder / "outcome.json").is_file() and status_of(folder) == "running":
        raise StoreError(
            f"the run {folder.name} is being solved, clean it once it is over", code="E804"
        )
    root = folder.parent.parent if (folder / "outcome.json").is_file() else folder
    rewritten = []
    for top in sorted(folder.iterdir()):
        if top.name not in names:
            continue
        targets = [top] if top.is_file() else sorted(p for p in top.rglob("*") if p.is_file())
        for path in targets:
            if not _is_text(path):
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
    """Every text file of a folder, including those inside the Zarr stores.

    Parameters
    ----------
    folder : Path
        Folder to walk, Zarr stores included. Set in `runs.privacy.privacy` or
        `pipeline.publish._leaks`.

    Returns
    -------
    list[Path]
        Files that hold text, sorted.
    """
    return [p for p in sorted(Path(folder).rglob("*")) if p.is_file() and _is_text(p)]


# %% what betrays the machine
def _is_text(path: Path) -> bool:
    """Tell whether a file holds text, whatever its suffix: a `.env` or a `.sh` holds secrets too.

    Parameters
    ----------
    path : Path
        File to look at. Set in `runs.privacy.text_files` and `runs.privacy.clean`.

    Returns
    -------
    bool
        True for a suffix of `TEXT_SUFFIXES`, else when its start has no control character.
    """
    if path.suffix.lower() in TEXT_SUFFIXES:
        return True
    if any(part.endswith(".zarr") for part in path.parts):
        return False  # the chunks of an array
    with path.open("rb") as file:
        start = file.read(8192)
    return not any(byte < 9 or 13 < byte < 32 for byte in start)


def names_a_secret(line: str) -> bool:
    """Tell whether a line of text holds a password or a key.

    Parameters
    ----------
    line : str
        Line of text.

    Returns
    -------
    bool
        True when it does. A place already redacted is no secret.
    """
    return any(one.search(line) for one in (SECRET, URL_SECRET, QUERY_SECRET))


def without_secrets(text: str) -> str:
    """The same text with the passwords and the keys of its addresses taken out.

    Parameters
    ----------
    text : str
        Text of a document that leaves the machine. Set in
        `runs.formats.copy_inputs` or `runs.privacy.redacted`.

    Returns
    -------
    str
        Text with `<secret>` in the place of each one.
    """
    text = QUERY_SECRET.sub(rf"\1{REDACTED_SECRET}", text)
    return URL_SECRET.sub(rf"\1{REDACTED_SECRET}", text)


# %% redacting
def _redact_document(path: Path, text: str, root: Path) -> str:
    """Redact one document: as JSON when it parses, line by line when it is JSON Lines.

    Parameters
    ----------
    path : Path
        File of the document, whose suffix selects JSON, JSON Lines or plain text. Set in
        `runs.privacy.clean`.
    text : str
        Content of the document. Set in `runs.privacy.clean`.
    root : Path
        Folder under which an absolute path is made relative. Set in `runs.privacy.clean`.

    Returns
    -------
    str
        Redacted content.
    """
    if path.suffix == ".json":
        try:
            return canonical_json(_redact_value(json.loads(text), root), indent=2) + "\n"
        except ValueError:
            return redacted(text, root)
    if path.suffix == ".jsonl":
        out = []
        for line in text.splitlines():
            if not line.strip():
                continue
            try:
                out.append(canonical_json(_redact_value(json.loads(line), root)))
            except ValueError:
                out.append(redacted(line, root))
        return "\n".join(out) + "\n"
    return redacted(text, root)


def _redact_value(value, root: Path):
    """The same value without the redacted keys and with its strings redacted.

    Parameters
    ----------
    value : object
        Value parsed from JSON. Set in `runs.privacy._redact_document`.
    root : Path
        Folder under which an absolute path is made relative. Set in `runs.privacy.clean`.

    Returns
    -------
    object
        Same value without the redacted keys and with redacted strings.
    """
    if isinstance(value, dict):
        return {k: _redact_value(v, root) for k, v in value.items() if k not in REDACTED_KEYS}
    if isinstance(value, list):
        return [_redact_value(item, root) for item in value]
    if isinstance(value, str):
        return redacted(value, root)
    return value


def redacted(text: str, root: Path) -> str:
    """One text without host, user, absolute paths (relative to `root` under it), e-mails, secrets.

    Parameters
    ----------
    text : str
        Text to redact. Set in `runs.privacy._redact_document` or `runs.privacy.clean`.
    root : Path
        Folder under which an absolute path is made relative. Set in `runs.privacy.clean`.

    Returns
    -------
    str
        Redacted text.
    """

    def relative(match: re.Match) -> str:
        """Replace one absolute path found in the text.

        Parameters
        ----------
        match : re.Match
            Match of a POSIX or Windows absolute path.

        Returns
        -------
        str
            Path relative to the root, or `REDACTED_PATH` when outside it.
        """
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
    text = without_secrets(text)
    text = WINDOWS_PATH.sub(relative, text)
    text = POSIX_PATH.sub(relative, text)
    text = EMAIL.sub(REDACTED_MAIL, text)
    return SECRET.sub(lambda m: f"{m.group(1)}{m.group(2)}{REDACTED_SECRET}", text)
