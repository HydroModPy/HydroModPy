"""The network client of the data sources: guarded URLs, retries, paging, pinned downloads.

Every remote byte a source reads passes here. One `requests.Session` is opened per public
call and closed at its end, so there is no global session and two runs share nothing. The
session never trusts the environment (no proxy, no netrc, no CA override): the bounds of
the `Call` are the only policy.

The host of each hop of a redirect is checked against `call.bounds`, a private address is
refused unless its host is named in the bounds, a plain `http` URL is refused unless a
sha256 is pinned, and a download stops at the byte ceiling of the bounds. A refusal of the
bounds is E107, a transport failure E205, a refusal of the remote service E204 and a pinned
digest that does not match E203.
"""

from __future__ import annotations

import email.message
import hashlib
import ipaddress
import os
import random
import socket
import time
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import parse_qsl, urljoin, urlsplit

from hydromodpy.call import Call, OutOfBounds, host_key, require_host
from hydromodpy.errors import ConfigError, DataError

RETRIES = 4
BACKOFF_S = 0.5
BACKOFF_CAP_S = 30.0
RETRY_STATUSES = frozenset({408, 425, 429, 500, 502, 503, 504})
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
MAX_HOPS = 5
CHUNK = 64 * 1024
SIGNATURE_KEYS = frozenset({"x-amz-signature", "signature", "token", "sig"})
"""Query keys of a signed URL. A user URL that carries one is refused."""


@dataclass(frozen=True)
class Fetched:
    """A downloaded file: where it is, its digest and what the server said about it."""

    path: Path
    sha256: str
    size: int
    final_url: str
    etag: str | None = None
    last_modified: str | None = None
    content_type: str | None = None
    filename: str | None = None  # the name of `Content-Disposition`, if any


@dataclass(frozen=True)
class Resolved:
    """The final URL of a redirect chain and the headers of its last answer."""

    url: str
    etag: str | None = None
    last_modified: str | None = None
    content_length: int | None = None


def _refuse_host(call: Call, host: str, why: str) -> None:
    try:
        require_host(call.bounds, host, why)
    except OutOfBounds as error:
        raise ConfigError(str(error), code="E107") from error


def guard_host(call: Call, host: str, *, what: str, resolve_dns: bool = True) -> None:
    """Refuse a host the bounds do not allow, and a non-public address nobody named."""
    if not host:
        raise ConfigError(f"{what} names no host. Give a full URL", code="E107")
    if call.bounds.hosts is not None:
        _refuse_host(call, host, what)
    if not resolve_dns:
        return
    named = call.bounds.hosts is not None and host_key(host) in call.bounds.hosts
    try:
        found = socket.getaddrinfo(host, None)
    except socket.gaierror as error:
        raise DataError(
            f"could not resolve host {host!r} ({error}). Check the name and the connection",
            code="E205",
        ) from error
    for entry in found:
        try:
            ip = ipaddress.ip_address(entry[4][0])
        except ValueError:
            continue
        target = getattr(ip, "ipv4_mapped", None) or ip
        if (not target.is_global or target.is_multicast) and not named:
            raise ConfigError(
                f"host {host!r} resolved to the non-public address {entry[4][0]!r}. "
                "Name the host in the allowed hosts of the call to use it",
                code="E107",
            )


def guard_url(
    call: Call,
    url: str,
    *,
    pinned: bool = False,
    resolve_dns: bool = True,
    check_signatures: bool = True,
) -> None:
    """Check a URL: https (http only with a pinned sha256), no credentials, no signature.

    A target a server chose in a redirect is checked with `check_signatures=False`: release
    assets carry a signed query on their target and stay public. The host and address
    guards hold at every hop.
    """
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    if scheme not in ("https", "http"):
        raise ConfigError(
            f"URL {url!r} scheme {scheme!r} is not supported. Use https, or http with a pinned sha256",
            code="E107",
        )
    if scheme == "http" and not pinned:
        raise ConfigError(
            f"URL {url!r} uses http without a pinned sha256. Use https or pin the sha256",
            code="E107",
        )
    if parts.username is not None or parts.password is not None:
        raise ConfigError(
            f"URL {url!r} carries embedded credentials. Remove user:password from the URL",
            code="E107",
        )
    if check_signatures:
        for key, _ in parse_qsl(parts.query, keep_blank_values=True):
            if key.lower() in SIGNATURE_KEYS:
                raise ConfigError(
                    f"URL {url!r} carries the signature parameter {key!r}. Remove it from the URL",
                    code="E107",
                )
    guard_host(call, parts.hostname or "", what=f"fetch guard for {url}", resolve_dns=resolve_dns)


def _retry_after(value: str) -> float | None:
    text = value.strip()
    if not text:
        return None
    try:
        seconds = float(text)
        if seconds >= 0:
            return seconds
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    return None if when is None else max(0.0, when.timestamp() - time.time())


def _delay(attempt: int, retry_after: str | None, backoff: float) -> float:
    if retry_after is not None:
        seconds = _retry_after(retry_after)
        if seconds is not None:
            return min(seconds, BACKOFF_CAP_S)
    base = min(BACKOFF_CAP_S, backoff * 2**attempt)
    return base + random.SystemRandom().uniform(0, base * 0.25)


def _session() -> Any:
    import requests

    session = requests.Session()
    session.trust_env = False  # no proxy, netrc or CA of the environment
    return session


def _once(session: Any, call: Call, method: str, url: str, kw: dict, backoff: float, retries: int):
    """One request with the retries and the backoff of the v2."""
    import requests

    for attempt in range(retries + 1):
        try:
            resp = session.request(method, url, allow_redirects=False, **kw)
        except requests.RequestException as error:
            if attempt >= retries:
                raise DataError(
                    f"HTTP {method} {url} failed after {retries + 1} attempts: {error}. "
                    "Check the connection and try again",
                    code="E205",
                ) from error
            time.sleep(_delay(attempt, None, backoff))
            continue
        if resp.status_code in RETRY_STATUSES and attempt < retries:
            delay = _delay(attempt, resp.headers.get("Retry-After"), backoff)
            resp.close()
            time.sleep(delay)
            continue
        return resp
    raise DataError(f"HTTP {method} {url} failed after {retries + 1} attempts", code="E205")


def _send(
    session: Any,
    call: Call,
    method: str,
    url: str,
    *,
    pinned: bool = False,
    follow: bool = True,
    backoff: float = BACKOFF_S,
    retries: int = RETRIES,
    timeout: float | None = None,
    **kw: Any,
):
    """Send a request, following redirects by hand with the guards of every hop."""
    guard_url(call, url, pinned=pinned)
    kw["timeout"] = timeout if timeout is not None else call.bounds.timeout_s
    current = url
    for hop in range(MAX_HOPS + 1):
        resp = _once(session, call, method, current, kw, backoff, retries)
        target = resp.headers.get("Location")
        if not (follow and resp.status_code in REDIRECT_STATUSES and target):
            return resp
        if hop >= MAX_HOPS:
            resp.close()
            raise DataError(
                f"HTTP {method} {url} exceeded {MAX_HOPS} redirects. Check the URL", code="E205"
            )
        resp.close()
        current = urljoin(current, target)
        guard_url(call, current, pinned=pinned, check_signatures=False)
        kw.pop("params", None)  # the target of a redirect carries its own query
    raise DataError(f"HTTP {method} {url} did not settle", code="E205")


def get(
    call: Call,
    url: str,
    params: dict[str, Any] | None = None,
    *,
    headers: dict[str, str] | None = None,
    timeout: float | None = None,
    backoff: float = BACKOFF_S,
):
    """GET a URL and return the response, whatever its status, with its body read."""
    session = _session()
    try:
        return _send(
            session,
            call,
            "GET",
            url,
            params=params,
            headers=headers,
            timeout=timeout,
            backoff=backoff,
        )
    finally:
        session.close()


def _json(session: Any, call: Call, url: str, params, timeout, backoff):
    import requests

    resp = _send(session, call, "GET", url, params=params, timeout=timeout, backoff=backoff)
    try:
        if resp.status_code == 404:
            return None
        if resp.status_code >= 400:
            raise DataError(
                f"HTTP GET {url} failed: status {resp.status_code}. Check the request", code="E204"
            )
        try:
            return resp.json()
        except (ValueError, requests.RequestException) as error:
            raise DataError(
                f"the answer of {url} is not valid JSON ({error}). Try again later", code="E204"
            ) from error
    finally:
        resp.close()


def get_json(
    call: Call,
    url: str,
    params: dict[str, Any] | None = None,
    *,
    timeout: float | None = None,
    backoff: float = BACKOFF_S,
):
    """GET a JSON document. None on a 404 and only on a 404: any other failure raises E204."""
    session = _session()
    try:
        return _json(session, call, url, params, timeout, backoff)
    except DataError as error:
        if error.code == "E205":  # the transport gave up: the service refused
            raise DataError(f"HTTP GET {url} failed: {error.message}", code="E204") from error
        raise
    finally:
        session.close()


def pages(
    call: Call,
    url: str,
    params: dict[str, Any] | None = None,
    *,
    size: int = 1000,
    data_key: str = "data",
    count_key: str = "count",
    timeout: float | None = None,
    backoff: float = BACKOFF_S,
) -> list[dict]:
    """Collect every record of a paged JSON endpoint (`size` and `page` from 1, ONDE style)."""
    query = {**(params or {}), "size": size, "page": 1}
    records: list[dict] = []
    last = 1
    session = _session()
    try:
        while query["page"] <= last:
            payload = _json(session, call, url, dict(query), timeout, backoff)
            if payload is None:
                break
            found = payload.get(data_key, [])
            records.extend(found)
            if query["page"] == 1:
                last = max(1, -(-payload.get(count_key, len(found)) // size))
            query["page"] += 1
    finally:
        session.close()
    return records


def _disposition_name(header: str | None) -> str | None:
    if not header:
        return None
    message = email.message.Message()
    message["Content-Disposition"] = header
    name = message.get_filename()
    return PurePosixPath(name.replace("\\", "/")).name or None if name else None


def resolve(call: Call, url: str, *, pinned: bool = False, backoff: float = BACKOFF_S) -> Resolved:
    """Follow the redirects of a HEAD request, the guards at every hop, and keep its headers."""
    session = _session()
    try:
        guard_url(call, url, pinned=pinned)
        current, etag, modified, length = url, None, None, None
        for hop in range(MAX_HOPS + 1):
            resp = _send(
                session, call, "HEAD", current, pinned=pinned, follow=False, backoff=backoff
            )
            etag = resp.headers.get("ETag") or etag
            modified = resp.headers.get("Last-Modified") or modified
            size = resp.headers.get("Content-Length")
            length = int(size) if size and size.isdigit() else length
            target = resp.headers.get("Location")
            resp.close()
            if resp.status_code not in REDIRECT_STATUSES or not target:
                return Resolved(current, etag, modified, length)
            if hop >= MAX_HOPS:
                break
            current = urljoin(current, target)
            guard_url(call, current, pinned=pinned, check_signatures=False)
        raise DataError(
            f"too many redirects for {url} (more than {MAX_HOPS}). Check the URL", code="E205"
        )
    finally:
        session.close()


def download(
    call: Call,
    url: str,
    path: Path | str,
    sha256: str | None = None,
    *,
    backoff: float = BACKOFF_S,
) -> Fetched:
    """Download a URL to `path`: atomic, under the byte ceiling, and checked against `sha256`."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    final = resolve(call, url, pinned=bool(sha256), backoff=backoff)
    partial = target.with_name(f".{target.name}.{os.getpid()}.part")
    ceiling = call.bounds.max_download_bytes
    session = _session()
    try:
        resp = _send(
            session,
            call,
            "GET",
            final.url,
            pinned=bool(sha256),
            follow=False,
            stream=True,
            backoff=backoff,
        )
        try:
            if not 200 <= resp.status_code < 300:
                raise DataError(
                    f"HTTP GET {final.url} failed: status {resp.status_code}. Check the URL",
                    code="E205",
                )
            digest, total = hashlib.sha256(), 0
            try:
                with open(partial, "wb") as sink:
                    for chunk in resp.iter_content(chunk_size=CHUNK):
                        total += len(chunk)
                        if total > ceiling:
                            raise ConfigError(
                                f"download of {url} exceeded the byte ceiling ({ceiling} bytes) of the call. "
                                "Raise max_download_bytes in the bounds",
                                code="E107",
                            )
                        sink.write(chunk)
                        digest.update(chunk)
            except BaseException as error:
                partial.unlink(missing_ok=True)
                import requests

                if isinstance(error, requests.RequestException):
                    raise DataError(
                        f"connection lost while reading {url} ({error}). Try again", code="E205"
                    ) from error
                raise
            headers = resp.headers
        finally:
            resp.close()
    finally:
        session.close()
    found = digest.hexdigest()
    if sha256 is not None and found != sha256:
        partial.unlink(missing_ok=True)
        raise DataError(
            f"{target.name} downloaded from {url} hashes to {found}, and the config pins sha256 "
            f"{sha256} for it. Nothing was kept. Check the pin or the URL",
            code="E203",
        )
    os.replace(partial, target)
    return Fetched(
        path=target,
        sha256=found,
        size=total,
        final_url=final.url,
        etag=headers.get("ETag") or final.etag,
        last_modified=headers.get("Last-Modified") or final.last_modified,
        content_type=headers.get("Content-Type"),
        filename=_disposition_name(headers.get("Content-Disposition")),
    )
