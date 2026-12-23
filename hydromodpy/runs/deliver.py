"""Deliver files to a local folder or an `ftp://`, `ftps://` or `sftp://` address.

    deliver([published], "ftp://host/depot/", "credentials.toml", call=call)

Each file goes up under a `.part` name, is renamed once whole, size-checked, retried, and recorded in `published.jsonl` of the run that holds it.
"""

from __future__ import annotations

import contextlib
import ftplib
import hashlib
import os
import posixpath
import shutil
import ssl
import time
import tomllib
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from pydantic import ValidationError, model_validator

from hydromodpy.call import Call, OutOfBounds, require_host, require_path
from hydromodpy.errors import ConfigError, DataError, NotFoundError, UsageError
from hydromodpy.io import canonical_json, sha256_file
from hydromodpy.options import Options
from hydromodpy.runs.folder import now
from hydromodpy.store import FORMAT

CREDENTIALS = Path("~/.config/hydromodpy/credentials.toml")
"""Where the passwords are, outside every project."""

PUBLISHED, PUBLISHED_SCHEMA = "published.jsonl", "hydromodpy.published"
PART = ".part"  # the suffix of a name while its bytes are still being pushed
CREDENTIAL_SCHEMES = frozenset({"ftp", "ftps", "sftp", "http", "https"})


class HostBlock(Options):
    """One `[[host]]` block of the credentials file: who reaches one address prefix, and how."""

    choices = ({"password": (), "password_file": ()},)

    prefix: str
    user: str = ""
    password: str | None = None
    password_file: Path | None = None
    key_file: Path | None = None
    host_fingerprint: str | None = None

    @model_validator(mode="after")
    def _checked(self) -> HostBlock:
        """`key_file` and `host_fingerprint` need an address in sftp://"""
        scheme = urlsplit(self.prefix).scheme.lower()
        if scheme not in CREDENTIAL_SCHEMES:
            raise ValueError(f"no scheme in the prefix {self.prefix!r}")
        if (self.key_file or self.host_fingerprint) and scheme != "sftp":
            raise ValueError("key_file or host_fingerprint need an sftp:// prefix")
        return self

    def secret(self) -> str | None:
        """Give the password of the block, read from `password_file` when `password` is not set.

        Returns
        -------
        str | None
            Password, None when the block gives none.
        """
        if self.password is not None:
            return self.password
        return (
            self.password_file.expanduser().read_text().rstrip("\r\n")
            if self.password_file
            else None
        )


def without_password(url: str) -> str:
    """The address itself, refused when it holds a password: a run writes it in its folder.

    Parameters
    ----------
    url : str
        Address to check. Set in `runs.deliver.deliver` or `runs.export.check`.

    Returns
    -------
    str
        The same address.

    Raises
    ------
    ConfigError
        When the address holds a password.
    """
    if urlsplit(url).password is not None:
        raise ConfigError(
            f"an address to deliver to holds a password for {urlsplit(url).hostname}: write it "
            f"in {CREDENTIALS}, and the address without it",
            code="E108",
        )
    return url


def deliver(
    paths: Path | str | Iterable[Path | str],
    url: str | Path,
    credentials: Path | str = CREDENTIALS,
    *,
    call: Call | None = None,
    tries: int = 3,
    wait_s: float = 1.0,
) -> list[str]:
    """Send files to a local folder or an `ftp://`, `ftps://` or `sftp://` address.

    Give the address each file landed on. A file that fails is sent again, `tries` times in all,
    after `wait_s`, then twice as long.

    Parameters
    ----------
    paths : Path | str | Iterable[Path | str]
        File or folder to send, or several of them. Set in `runs.export.export`.
    url : str | Path
        Local folder, or `ftp://`, `ftps://` or `sftp://` address. Set in `runs.export.export`.
    credentials : Path | str, optional
        TOML file of the passwords, outside every project.
    call : Call | None, optional
        Bounds that limit the hosts and the paths, None for no limit. From `Prepared.call` or set in
        `pipeline.run.run`.
    tries : int, optional
        Number of attempts of each file. From `ExportOptions.delivery_tries`.
    wait_s : float, optional
        Wait before the second attempt, in seconds, then twice as long. From
        `ExportOptions.delivery_wait`.

    Returns
    -------
    list[str]
        Address each file landed on.

    Raises
    ------
    UsageError
        When the scheme is unknown or there is no file to deliver.
    """
    url = without_password(os.fspath(url))
    scheme = urlsplit(url).scheme.lower()
    if scheme not in SCHEMES:
        msg = f"the address {url!r} is no local folder nor an ftp://, ftps:// or sftp:// one"
        raise UsageError(msg, code="E001")
    files = _files_of(paths)
    if not files:
        raise UsageError("no file to deliver", code="E001")
    credential: HostBlock | None = None
    if scheme in ("", "file"):
        folder = Path(urlsplit(url).path if scheme == "file" else url).expanduser()
        _refuse_out_of_bounds(require_path, call, folder, f"deliver to {folder}")
        if not (folder.is_file() and len(files) == 1):
            folder.mkdir(parents=True, exist_ok=True)
        dests = [str(folder / name) if folder.is_dir() else str(folder) for _, name in files]
    else:
        credential = credential_for(url, credentials, call)
        dests = [f"{url.rstrip('/')}/{name}" for _, name in files]
    for (local, name), dest in zip(files, dests, strict=True):
        _record(
            files[0][0], name, url, local, _push(scheme, local, dest, credential, tries, wait_s)
        )
    return dests


def _files_of(paths: Path | str | Iterable) -> list[tuple[Path, str]]:
    """List the files to deliver with the name each one takes.

    Parameters
    ----------
    paths : Path | str | Iterable
        File or folder, or several of them. Set in `runs.export.export`.

    Returns
    -------
    list[tuple[Path, str]]
        (file, name) pairs, the name of a file in a folder relative to that folder.

    Raises
    ------
    NotFoundError
        When a path does not exist.
    """
    items = [paths] if isinstance(paths, Path | str) else list(paths)
    out = []
    for item in items:
        path = Path(item).expanduser()
        if not path.exists():
            raise NotFoundError(f"no file or folder at {path}, nothing to deliver", code="E002")
        if path.is_file():
            out.append((path, path.name))
            continue
        out += [(p, p.relative_to(path).as_posix()) for p in sorted(path.rglob("*")) if p.is_file()]
    return out


def _push(
    scheme: str, local: Path, dest: str, credential: HostBlock | None, tries: int, wait_s: float
) -> int:
    """Send one file, with new attempts, and check its size.

    Parameters
    ----------
    scheme : str
        Scheme of the address, empty for a local path. Set in `runs.deliver.deliver`.
    local : Path
        File to send. Set in `runs.deliver.deliver`.
    dest : str
        Address the file takes. Set in `runs.deliver.deliver`.
    credential : HostBlock | None
        Block of the credentials file, None for a local folder. Set in `runs.deliver.deliver`.
    tries : int
        Number of attempts. From `ExportOptions.delivery_tries`.
    wait_s : float
        Wait before the second attempt, in seconds, then twice as long. From
        `ExportOptions.delivery_wait`.

    Returns
    -------
    int
        Number of attempts used.

    Raises
    ------
    DataError
        When every attempt fails.
    """
    last: BaseException | None = None
    for attempt in range(tries):
        try:
            size = SCHEMES[scheme](local, dest, credential)
            if size == local.stat().st_size:
                return attempt + 1
            msg = f"{dest} holds {size} bytes, {local.name} holds {local.stat().st_size}"
            last = DataError(msg, code="E205")
        except (OSError, ftplib.Error, DataError) as error:
            last = error
        if attempt < tries - 1:
            time.sleep(wait_s * 2**attempt)
    msg = f"delivery of {local.name} to {dest} failed after {tries} attempts: {last}"
    raise DataError(msg, code="E205")


def _record(source: Path, name: str, url: str, local: Path, attempts: int) -> None:
    """Append the delivery of a file to `published.jsonl` of the run that holds the source.

    Parameters
    ----------
    source : Path
        First file delivered, whose run folder receives the line. From `runs.deliver._files_of`.
    name : str
        Name the file takes at the address. Set in `runs.deliver.deliver`.
    url : str
        Address of the delivery. Set in `runs.deliver.deliver`.
    local : Path
        File sent. Set in `runs.deliver.deliver`.
    attempts : int
        Number of attempts used. From `runs.deliver._push`.
    """
    home = source if source.is_dir() else source.parent
    home = next((p for p in (home, *home.parents) if (p / "outcome.json").is_file()), home)
    line = {"schema": PUBLISHED_SCHEMA, "version": str(FORMAT), "kind": "delivery"}
    line |= {"at": now(), "file": name, "to": url, "state": "delivered"}
    line |= {"sha256": sha256_file(local), "bytes": local.stat().st_size, "attempts": attempts}
    with (home / PUBLISHED).open("a", encoding="utf-8") as handle:
        handle.write(canonical_json(line) + "\n")


def _refuse_out_of_bounds(check: Callable, call: Call | None, what: Any, why: str) -> None:
    """Apply a check of the bounds and refuse with a configuration error.

    Parameters
    ----------
    check : Callable
        `require_host` or `require_path`.
    call : Call | None
        Bounds of the delivery, None to check nothing. From `Prepared.call` or set in
        `pipeline.run.run`.
    what : Any
        Host or path to check. Set in `runs.deliver.credential_for` or `runs.deliver.deliver`.
    why : str
        Start of the refusal message. Set in `runs.deliver.credential_for` or
        `runs.deliver.deliver`.

    Raises
    ------
    ConfigError
        When the bounds do not allow it.
    """
    if call is not None:
        try:
            check(call.bounds, what, why)
        except OutOfBounds as error:
            raise ConfigError(str(error), code="E107") from error


def credential_for(url: str, credentials: Path | str, call: Call | None) -> HostBlock:
    """Give the `[[host]]` block with the longest prefix that holds an address.

    Parameters
    ----------
    url : str
        Address to deliver to. Set in `runs.deliver.deliver`.
    credentials : Path | str
        TOML file of the passwords.
    call : Call | None
        Bounds of the delivery, None to check nothing. From `Prepared.call` or set in
        `pipeline.run.run`.

    Returns
    -------
    HostBlock
        Block for the address.

    Raises
    ------
    ConfigError
        When no block answers the address.
    UsageError
        When the address names no host.
    """
    parts = urlsplit(url)
    host = parts.hostname or ""
    if not host:
        raise UsageError(f"the address {url!r} names no host", code="E001")
    _refuse_out_of_bounds(require_host, call, host, f"deliver to {url}")
    key = f"{parts.scheme.lower()}://{(parts.netloc or '').lower()}{parts.path}"
    best, best_len = None, -1
    for block in _load_credentials(credentials, call):
        p = urlsplit(block.prefix)
        prefix = f"{p.scheme.lower()}://{(p.netloc or '').lower()}{p.path}"
        inside = key == prefix or key.startswith(prefix.rstrip("/") + "/")
        if inside and len(prefix) > best_len:
            best, best_len = block, len(prefix)
    if best is None:
        msg = f"no [[host]] block of {credentials} answers {url}: add one for {parts.scheme}://{parts.netloc}/"
        raise ConfigError(msg, code="E108")
    return best


def _load_credentials(credentials: Path | str, call: Call | None) -> list[HostBlock]:
    """Read the blocks of the credentials file.

    Parameters
    ----------
    credentials : Path | str
        TOML file of the passwords.
    call : Call | None
        Bounds of the delivery, whose root must not hold the file, None to skip this check. From
        `Prepared.call` or set in `pipeline.run.run`.

    Returns
    -------
    list[HostBlock]
        Blocks of the file.

    Raises
    ------
    ConfigError
        When the file is missing, inside the project, readable by others or wrong.
    """
    path = Path(credentials).expanduser()
    if not path.is_file():
        raise ConfigError(
            f"no credentials file at {path}, write a [[host]] block with prefix, user and password",
            code="E108",
        )
    if call is not None and path.resolve().is_relative_to(Path(call.root).resolve()):
        msg = f"credentials live outside every project, but {path} sits under {call.root}"
        raise ConfigError(msg, code="E108")
    if os.name == "posix" and path.stat().st_mode & 0o077:
        mode = oct(path.stat().st_mode & 0o777)
        raise ConfigError(
            f"{path} is readable by group or others (mode {mode}), chmod 600", code="E108"
        )
    try:
        document = tomllib.loads(path.read_text())
        blocks = [HostBlock.model_validate(e) for e in document.get("host", [])]
    except (OSError, tomllib.TOMLDecodeError, ValidationError) as error:
        raise ConfigError(f"the credentials file {path} is wrong: {error}", code="E108") from error
    if len({block.prefix for block in blocks}) != len(blocks):
        raise ConfigError(f"two [[host]] blocks of {path} carry the same prefix", code="E108")
    return blocks


def _send_file(local: Path, url: str, credential: HostBlock | None) -> int:
    """Copy a file to a local path, under a `.part` name until it is whole.

    Parameters
    ----------
    local : Path
        File to send.
    url : str
        Destination path.
    credential : HostBlock | None
        Not used for a local path.

    Returns
    -------
    int
        Size at the destination, in bytes.
    """
    dest = Path(url)
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + PART)
    shutil.copyfile(local, part)
    part.replace(dest)
    return dest.stat().st_size


def _send_ftp(local: Path, url: str, credential: HostBlock | None, *, tls: bool = False) -> int:
    """Send a file by FTP, with TLS when asked.

    Parameters
    ----------
    local : Path
        File to send.
    url : str
        Address the file takes.
    credential : HostBlock | None
        Block of the credentials file, None for an empty login.
    tls : bool, optional
        True for FTP with explicit TLS.

    Returns
    -------
    int
        Size on the server, in bytes.
    """
    parts = urlsplit(url)
    host, port = parts.hostname or "", parts.port or 21  # ftps is explicit TLS, on the same port
    client = ftplib.FTP_TLS(context=ssl.create_default_context()) if tls else ftplib.FTP()
    client.connect(host, port, timeout=30)
    try:
        client.login(
            credential.user if credential else "", credential.secret() if credential else ""
        )
        if tls:
            client.prot_p()
        remote = parts.path or "/"
        client.cwd("/")  # the folders of the address start at the root, not at the login folder
        for part in [p for p in posixpath.dirname(remote).split("/") if p]:
            with contextlib.suppress(ftplib.error_perm):
                client.mkd(part)  # fails when the part exists
            client.cwd(part)
        with local.open("rb") as handle:
            client.storbinary(f"STOR {remote}{PART}", handle)
        client.rename(f"{remote}{PART}", remote)
        size = client.size(remote)
    finally:
        with contextlib.suppress(OSError, ftplib.Error):
            client.quit()
        client.close()
    return size


def _send_ftps(local: Path, url: str, credential: HostBlock | None) -> int:
    """Send a file by FTP with explicit TLS.

    Parameters
    ----------
    local : Path
        File to send.
    url : str
        Address the file takes.
    credential : HostBlock | None
        Block of the credentials file, None for an empty login.

    Returns
    -------
    int
        Size on the server, in bytes.
    """
    return _send_ftp(local, url, credential, tls=True)


def check_host_key(credential: HostBlock | None, host: str, key: bytes) -> None:
    """Refuse a server whose key is not the `host_fingerprint` of the credentials file.

    Parameters
    ----------
    credential : HostBlock | None
        Block of the credentials file, None without one.
    host : str
        Name of the server.
    key : bytes
        Public host key of the server. Set in `runs.deliver._send_sftp.Known.missing_host_key`.

    Raises
    ------
    ConfigError
        When the block gives no fingerprint or another one.
    """
    wanted = credential.host_fingerprint if credential else None
    digest = hashlib.sha256(key).hexdigest()
    if wanted is None:
        raise ConfigError(
            f"the server {host} is not in known_hosts: check its key, then write "
            f'host_fingerprint = "sha256:{digest}" in its [[host]] block',
            code="E108",
        )
    if wanted.lower().removeprefix("sha256:") != digest:
        raise ConfigError(
            f"the host key of {host} is not the one of the credentials file", code="E108"
        )


def _send_sftp(local: Path, url: str, credential: HostBlock | None) -> int:
    """Send a file by SFTP.

    Parameters
    ----------
    local : Path
        File to send.
    url : str
        Address the file takes.
    credential : HostBlock | None
        Block of the credentials file, None for the defaults.

    Returns
    -------
    int
        Size on the server, in bytes.

    Raises
    ------
    UsageError
        When paramiko is not installed.
    """
    try:
        import paramiko
    except ImportError as error:
        msg = "sftp needs paramiko: install the sftp extra of HydroModPy"
        raise UsageError(msg, code="E001") from error
    parts = urlsplit(url)

    class Known(paramiko.MissingHostKeyPolicy):
        """Called before the password leaves, for a server the client does not know."""

        def missing_host_key(self, client, hostname, key):
            """Check the key of a server the client does not know.

            Parameters
            ----------
            client : paramiko.SSHClient
                Client that connects, not used.
            hostname : str
                Name of the server.
            key : paramiko.PKey
                Host key the server sends.
            """
            check_host_key(credential, hostname, key.asbytes())

    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(Known())
    if credential is None or credential.host_fingerprint is None:
        client.load_system_host_keys()
    username = (credential.user if credential else "") or None
    password = credential.secret() if credential else None
    keys = (
        {"key_filename": str(credential.key_file.expanduser())}
        if credential and credential.key_file
        else {}
    )
    client.connect(
        parts.hostname or "", port=parts.port or 22, username=username, password=password, **keys
    )
    try:
        sftp = client.open_sftp()
        remote = parts.path or "/"
        path = ""
        for part in [p for p in posixpath.dirname(remote).split("/") if p]:
            with contextlib.suppress(OSError):
                sftp.mkdir(path := f"{path}/{part}")
        with local.open("rb") as handle:
            sftp.putfo(handle, f"{remote}{PART}")
        with contextlib.suppress(OSError):
            sftp.remove(remote)  # there was nothing to replace
        sftp.rename(f"{remote}{PART}", remote)
        return sftp.stat(remote).st_size
    finally:
        client.close()


SCHEMES = {
    "": _send_file,
    "file": _send_file,
    "ftp": _send_ftp,
    "ftps": _send_ftps,
    "sftp": _send_sftp,
}
"""The sender of each scheme: `send(local, url, credential)` pushes the file to `url` under its `.part` name, renames it when whole, and gives the size it holds there."""
