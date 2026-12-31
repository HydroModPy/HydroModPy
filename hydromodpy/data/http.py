"""The network client of the data sources: guarded URLs, retries, paging, pinned downloads.

One `requests.Session` per public call, never trusting the environment; each redirect hop
is checked against `call.bounds`.

The numbers of the network and the address of each service are the table [data.network], which
the call carries in `call.network`. None of them changes a result. A limit of the call holds
over the table: the smaller of the two is taken.
"""

from __future__ import annotations

import email.message
import hashlib
import ipaddress
import os
import random
import re
import socket
import time
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import parse_qsl, urljoin, urlsplit

from pydantic import model_validator

from hydromodpy.call import Call, OutOfBounds, host_key, require_host
from hydromodpy.errors import ConfigError, DataError
from hydromodpy.events import count
from hydromodpy.options import Numbers, dev, expert

# %% constants
RETRY_STATUSES = frozenset({408, 425, 429, 500, 502, 503, 504})
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
CHUNK = 64 * 1024
HEAD_CHARS = 4096
"""Characters read at the head of an answer, to see whether it is a message."""
MESSAGE_CHARS = 300
"""Characters shown of the message a server sends in place of a file."""
SIGNATURE_KEYS = frozenset({"x-amz-signature", "signature", "token", "sig"})
"""Query keys of a signed URL. A user URL that carries one is refused."""


# %% what an answer holds
@dataclass(frozen=True)
class Fetched:
    """A downloaded file: where it is, its digest and what the server said about it.

    Parameters
    ----------
    path : Path
        File written.
    sha256 : str
        SHA-256 digest of the file.
    size : int
        Size of the file, in bytes.
    final_url : str
        Address after the redirects.
    etag : str | None, optional
        HTTP ETag, None when the server gives none.
    last_modified : str | None, optional
        HTTP Last-Modified, None when the server gives none.
    content_type : str | None, optional
        HTTP Content-Type, None when the server gives none.
    filename : str | None, optional
        File name of `Content-Disposition`, None when there is none.
    """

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
    """The final URL of a redirect chain and the headers of its last answer.

    Parameters
    ----------
    url : str
        Address after the redirects.
    etag : str | None, optional
        Last HTTP ETag of the chain, None when there is none.
    last_modified : str | None, optional
        Last HTTP Last-Modified of the chain, None when there is none.
    content_length : int | None, optional
        Size announced by the server in bytes, None when there is none.
    """

    url: str
    etag: str | None = None
    last_modified: str | None = None
    content_length: int | None = None


# %% the guards on a URL
def _refuse_host(call: Call, host: str, why: str) -> None:
    """Refuse a host the bounds of the call do not allow.

    Parameters
    ----------
    call : Call
        Its bounds list the allowed hosts.
    host : str
        Host name. Set in `data.http.guard_url`.
    why : str
        What asks for the host, for the message. Set in `data.http.guard_url`.

    Raises
    ------
    ConfigError
        When the host is not allowed.
    """
    try:
        require_host(call.bounds, host, why)
    except OutOfBounds as error:
        raise ConfigError(str(error), code="E107") from error


def guard_host(call: Call, host: str, *, what: str, resolve_dns: bool = True) -> None:
    """Refuse a host the bounds do not allow, and a non-public address nobody named.

    Parameters
    ----------
    call : Call
        Its bounds list the allowed hosts.
    host : str
        Host name. Set in `data.http.guard_url`.
    what : str
        What asks for the host, for the messages. Set in `data.http.guard_url`.
    resolve_dns : bool, optional
        Also resolve the host and check its addresses.

    Raises
    ------
    ConfigError
        When the host is empty, not allowed, or a non-public address the bounds do not name.
    DataError
        When the host cannot be resolved.
    """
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

    Parameters
    ----------
    call : Call
        Its bounds list the allowed hosts.
    url : str
        Address to check.
    pinned : bool, optional
        The file has a pinned SHA-256, which allows http.
    resolve_dns : bool, optional
        Also resolve the host and check its addresses.
    check_signatures : bool, optional
        Refuse a query key of `SIGNATURE_KEYS`.

    Raises
    ------
    ConfigError
        When the scheme, the credentials, a signature or the host is refused.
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


# %% options
class ServiceAddresses(Numbers):
    """[data.network.addresses] where each web service of the data sources answers.

    A service that moves is repaired by one line here. The hosts of the call still decide what a
    run may reach.
    """

    hubeau: str = dev(
        "https://hubeau.eaufrance.fr/api",
        description="Hub'Eau: gauging stations, piezometers, flow states and water quality.",
    )
    sim2: str = dev(
        "https://api.geosas.fr/edr/collections/safran-isba/cube",
        description="GeoSAS cube of the SIM2 climate reanalysis.",
    )
    geoplateforme_downloads: str = dev(
        "https://data.geopf.fr/telechargement",
        description="IGN Geoplateforme downloads: the BD ALTI and the OCS GE.",
    )
    geoplateforme_wms: str = dev(
        "https://data.geopf.fr/wms-r/wms",
        description="IGN Geoplateforme raster service, which draws the RGE ALTI.",
    )
    geoplateforme_wfs: str = dev(
        "https://data.geopf.fr/wfs/ows",
        description="IGN Geoplateforme vector service, which serves the BD TOPO.",
    )
    sandre_rivers: str = dev(
        "https://services.sandre.eaufrance.fr/geo/sandre",
        description="Sandre vector service of the BD Topage rivers.",
    )
    sandre_obstacles: str = dev(
        "https://services.sandre.eaufrance.fr/geo/obs",
        description="Sandre vector service of the obstacles to flow (ROE).",
    )
    eu_hydro: str = dev(
        "https://image.discomap.eea.europa.eu/arcgis/rest/services"
        "/EUHydro/EUHydro_RiverNetworkDatabase/MapServer",
        description="European Environment Agency map server of the EU-Hydro rivers.",
    )
    overpass: str = dev(
        "https://overpass-api.de/api/interpreter",
        description="Overpass server of the OpenStreetMap waterways.",
    )
    brgm_maps: str = dev(
        "https://infoterre.brgm.fr/telechargements/BDCharm50",
        description="BRGM folder of the geological map archives.",
    )
    worldcover: str = dev(
        "https://esa-worldcover.s3.eu-central-1.amazonaws.com",
        description="Store of the ESA WorldCover land cover tiles.",
    )
    shom_tides: str = dev(
        "https://services.data.shom.fr/maregraphie",
        description="SHOM service of the tide gauges.",
    )

    @model_validator(mode="after")
    def _guarded(self) -> ServiceAddresses:
        """A service address is an https URL without a password or a signature in it."""
        for name, url in self:
            try:
                guard_url(Call.local("."), url, resolve_dns=False)
            except ConfigError as error:
                raise ValueError(f"{name}: {error.message}") from error
        return self


class NetworkNumbers(Numbers):
    """[data.network] how the data sources use the network. No number here changes a result.

    A project file may make a wait or a download shorter than the call allows, never longer.
    """

    answer_time_limit: float = expert(
        30.0,
        gt=0,
        le=3600,
        unit="s",
        description="Longest wait for one request that has no limit of its own below, such as "
        "a download. Raise it on a slow connection.",
    )
    station_time_limit: float = expert(
        60.0,
        gt=0,
        le=3600,
        unit="s",
        description="Longest wait for one request to Hub'Eau or to the SHOM.",
    )
    climate_time_limit: float = expert(
        120.0,
        gt=0,
        le=3600,
        unit="s",
        description="Longest wait for the SIM2 climate cube. A long period over a large box "
        "takes longer.",
    )
    crossing_time_limit: float = expert(
        120.0,
        gt=0,
        le=3600,
        unit="s",
        description="Longest wait for one request of roads, railways or obstacles to flow.",
    )
    river_time_limit: float = expert(
        300.0,
        gt=0,
        le=3600,
        unit="s",
        description="Longest wait for one request of a river network (BD Topage, EU-Hydro, "
        "OpenStreetMap).",
    )
    retries: int = expert(
        4,
        ge=0,
        le=10,
        description="New tries after a request that failed, or that the server asks to repeat.",
    )
    retry_wait: float = dev(
        0.5,
        ge=0,
        le=60,
        unit="s",
        description="Wait before the first new try when the server names none. It doubles at "
        "each try.",
    )
    longest_retry_wait: float = dev(
        30.0,
        ge=0,
        le=300,
        unit="s",
        description="No wait between two tries is longer, the one a server asks included.",
    )
    retry_spread: float = dev(
        0.25,
        ge=0,
        le=1,
        unit="-",
        description="Random share added to a wait, so that many runs do not come back to a "
        "server at the same moment.",
    )
    redirects: int = dev(
        5,
        ge=0,
        le=20,
        description="Redirections followed from one address before the request is refused.",
    )
    largest_download: int | None = expert(
        None,
        gt=0,
        unit="bytes",
        unset="the limit of the call",
        examples=[500_000_000],
        description="Largest file one download may write. The limit of the call still holds "
        "when this number is larger, 2 GiB unless the command line says another.",
    )
    shared_download_wait: float = expert(
        3600.0,
        gt=0,
        le=86400,
        unit="s",
        description="Longest wait for another process that is downloading the same data.",
    )
    request_pause: float = dev(
        0.5,
        ge=0,
        le=60,
        unit="s",
        description="Pause between the parts of a long discharge series, which Hub'Eau asks for.",
    )
    page_records: int = dev(
        1000,
        ge=1,
        le=20_000,
        description="Records asked in one page of the ONDE flow states. Every page is read.",
    )
    empty_pages: int = dev(
        3,
        ge=1,
        le=100,
        description="Empty pages in a row after which the reading of a vector service stops. "
        "A count short of the announced one is then refused.",
    )
    most_features: int = dev(
        2_000_000,
        ge=1,
        description="EU-Hydro is refused past this number of features, so that a server which "
        "repeats its pages cannot keep a run going for ever.",
    )
    tile_pixels: int = dev(
        2500,
        ge=64,
        le=5000,
        unit="pixels",
        description="Side of one RGE ALTI tile asked to the IGN. A larger tile means fewer "
        "requests.",
    )
    tile_attempts: int = dev(
        2,
        ge=1,
        le=10,
        description="Times an RGE ALTI tile that cannot be read is asked.",
    )
    tile_origin_tolerance: float = dev(
        1e-6,
        ge=0,
        le=1,
        unit="m",
        description="An RGE ALTI tile whose origin differs more than this from the one asked is "
        "refused.",
    )
    listing_entries: int = dev(
        50,
        ge=1,
        le=1000,
        description="Entries asked of the Geoplateforme list of the BD ALTI archives of one "
        "department.",
    )
    station_request_days: int = dev(
        20_000,
        ge=1,
        le=20_000,
        unit="days",
        description="Days of discharge asked in one request. A longer period is cut in parts. "
        "Hub'Eau gives at most 20 000 values at once.",
    )
    sea_level_request_days: int = dev(
        31,
        ge=1,
        le=31,
        unit="days",
        description="Days of sea level asked to the SHOM in one request.",
    )
    addresses: ServiceAddresses = dev(
        ServiceAddresses(), description="Where each web service of the data sources answers."
    )


# %% one request and its retries
def network_of(call: Call) -> NetworkNumbers:
    """[data.network] of the run, its defaults for a call a script made.

    Parameters
    ----------
    call : Call
        Call of the run, whose `network` holds [data.network].

    Returns
    -------
    NetworkNumbers
        Numbers and addresses of the network.
    """
    return NetworkNumbers() if call.network is None else call.network


def _time_limit(call: Call, asked: float) -> float:
    """The wait for one request: the one asked, never past the one of the call.

    Parameters
    ----------
    call : Call
        Its bounds give the longest wait.
    asked : float
        Wait asked for one request, in s. Set in `data.http._send`.

    Returns
    -------
    float
        The smaller of the two, in s.
    """
    limit = call.bounds.timeout_s
    return asked if limit is None else min(asked, limit)


def _delay(attempt: int, retry_after: str | None, network: NetworkNumbers) -> float:
    """The wait before the next try: the one the server asked, else an exponential backoff.

    Parameters
    ----------
    attempt : int
        Number of the failed try, from 0. Set in `data.http._once`.
    retry_after : str | None
        HTTP Retry-After, seconds or a date, None when absent. Set in `data.http._once`.
    network : NetworkNumbers
        Wait numbers, from `data.http.network_of`.

    Returns
    -------
    float
        Wait in s.
    """
    if retry_after:
        text = retry_after.strip()
        try:
            seconds = float(text)
        except ValueError:
            try:
                when = parsedate_to_datetime(text)
            except (TypeError, ValueError):
                when = None
            seconds = None if when is None else max(0.0, when.timestamp() - time.time())
        if seconds is not None and seconds >= 0:
            return min(seconds, network.longest_retry_wait)
    base = min(network.longest_retry_wait, network.retry_wait * 2**attempt)
    return base + random.SystemRandom().uniform(0, base * network.retry_spread)


def _session() -> Any:
    """Open a session that ignores the environment.

    Returns
    -------
    Any
        A `requests.Session`.
    """
    import requests

    session = requests.Session()
    session.trust_env = False  # no proxy, netrc or CA of the environment
    return session


def _once(session: Any, call: Call, method: str, url: str, kw: dict):
    """One request with its retries, each after a longer wait.

    Parameters
    ----------
    session : Any
        Session of the requests, from `data.http._session`.
    call : Call
        Its network numbers give the retries.
    method : str
        HTTP method.
    url : str
        Address asked. Set in `data.http._send`.
    kw : dict
        Keyword arguments of the request.

    Returns
    -------
    requests.Response
        Answer, redirects not followed.

    Raises
    ------
    DataError
        When the request still fails after the retries.
    """
    import requests

    network = network_of(call)
    retries = network.retries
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
            time.sleep(_delay(attempt, None, network))
            continue
        if resp.status_code in RETRY_STATUSES and attempt < retries:
            delay = _delay(attempt, resp.headers.get("Retry-After"), network)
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
    redirected: bool = False,
    timeout: float | None = None,
    **kw: Any,
):
    """Send a request, following redirects by hand with the guards of every hop.

    `redirected` says that a server gave this URL: it may then carry the signature of a store.

    Parameters
    ----------
    session : Any
        Session of the requests, from `data.http._session`.
    call : Call
        Bounds and network numbers of the requests.
    method : str
        HTTP method.
    url : str
        Address asked.
    pinned : bool, optional
        The file has a pinned SHA-256, which allows http. Set in `data.http.download`.
    follow : bool, optional
        Follow the redirects.
    redirected : bool, optional
        A server gave this URL, so it may carry a signature. Set in `data.http.download` or
        `data.http.resolve`.
    timeout : float | None, optional
        Wait asked in s, None for `answer_time_limit`.
    **kw : Any
        Keyword arguments of the request.

    Returns
    -------
    requests.Response
        Answer of the last hop.

    Raises
    ------
    DataError
        When the request fails or redirects too many times.
    """
    guard_url(call, url, pinned=pinned, check_signatures=not redirected)
    network = network_of(call)
    kw["timeout"] = _time_limit(call, network.answer_time_limit if timeout is None else timeout)
    current = url
    for hop in range(network.redirects + 1):
        resp = _once(session, call, method, current, kw)
        target = resp.headers.get("Location")
        if not (follow and resp.status_code in REDIRECT_STATUSES and target):
            return resp
        if hop >= network.redirects:
            resp.close()
            raise DataError(
                f"HTTP {method} {url} exceeded {network.redirects} redirects. Check the URL",
                code="E205",
            )
        resp.close()
        current = urljoin(current, target)
        guard_url(call, current, pinned=pinned, check_signatures=False)
        kw.pop("params", None)  # the target of a redirect carries its own query
    raise DataError(f"HTTP {method} {url} did not settle", code="E205")


# %% reading an answer
def get(
    call: Call,
    url: str,
    params: dict[str, Any] | None = None,
    *,
    headers: dict[str, str] | None = None,
    timeout: float | None = None,
):
    """GET a URL and return the response, whatever its status, with its body read.

    Parameters
    ----------
    call : Call
        Bounds and network numbers of the request.
    url : str
        Address asked.
    params : dict[str, Any] | None, optional
        Query parameters.
    headers : dict[str, str] | None, optional
        HTTP headers.
    timeout : float | None, optional
        Wait asked in s, None for `answer_time_limit`.

    Returns
    -------
    requests.Response
        Answer with its body.
    """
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
        )
    finally:
        session.close()


def _json(session: Any, call: Call, url: str, params, timeout):
    """GET a JSON document in an open session.

    Parameters
    ----------
    session : Any
        Session of the requests, from `data.http._session`.
    call : Call
        Bounds and network numbers of the request.
    url : str
        Address asked.
    params : dict
        Query parameters, None for none.
    timeout : float
        Wait asked in s, None for `answer_time_limit`.

    Returns
    -------
    object
        Decoded document, or None on a 404.

    Raises
    ------
    DataError
        When the status is 400 or more, or the body is no JSON.
    """
    import requests

    resp = _send(session, call, "GET", url, params=params, timeout=timeout)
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
):
    """GET a JSON document. None on a 404 and only on a 404: any other failure raises E204.

    Parameters
    ----------
    call : Call
        Bounds and network numbers of the request.
    url : str
        Address asked.
    params : dict[str, Any] | None, optional
        Query parameters.
    timeout : float | None, optional
        Wait asked in s, None for `answer_time_limit`.

    Returns
    -------
    object
        Decoded document, or None.

    Raises
    ------
    DataError
        When the request fails for another reason than a 404.
    """
    session = _session()
    try:
        return _json(session, call, url, params, timeout)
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
    size: int | None = None,
    data_key: str = "data",
    count_key: str = "count",
    timeout: float | None = None,
) -> list[dict]:
    """Collect every record of a paged JSON endpoint (`size` and `page` from 1, ONDE style).

    Parameters
    ----------
    call : Call
        Bounds and network numbers of the requests.
    url : str
        Address of the endpoint. Set in `data.stations._onde_series`.
    params : dict[str, Any] | None, optional
        Query parameters, without `size` and `page`. Set in `data.stations._onde_series`.
    size : int | None, optional
        Records per page, None for `page_records`.
    data_key : str, optional
        Key of the records in an answer.
    count_key : str, optional
        Key of the total number of records.
    timeout : float | None, optional
        Wait asked in s, None for `answer_time_limit`.

    Returns
    -------
    list[dict]
        Records of all the pages.
    """
    size = network_of(call).page_records if size is None else size
    query = {**(params or {}), "size": size, "page": 1}
    records: list[dict] = []
    last = 1
    session = _session()
    try:
        while query["page"] <= last:
            payload = _json(session, call, url, dict(query), timeout)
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


# %% downloading a file
def _disposition_name(header: str | None) -> str | None:
    """Read the file name of a `Content-Disposition` header.

    Parameters
    ----------
    header : str | None
        Value of the header, or None. Set in `data.http.download`.

    Returns
    -------
    str | None
        File name without folders, or None.
    """
    if not header:
        return None
    message = email.message.Message()
    message["Content-Disposition"] = header
    name = message.get_filename()
    return PurePosixPath(name.replace("\\", "/")).name or None if name else None


def first_words(path: Path, content_type: str | None) -> str:
    """The first words of a downloaded text, without its tags, empty for a binary file.

    Parameters
    ----------
    path : Path
        File downloaded. Set in `data.http.download` or `data.source`.
    content_type : str | None
        Type the server gave it.

    Returns
    -------
    str
        At most `MESSAGE_CHARS` characters on one line.
    """
    said = (content_type or "").lower()
    if not any(word in said for word in ("text/", "xml", "json")):
        return ""
    with path.open(encoding="utf-8", errors="replace") as handle:
        text = handle.read(HEAD_CHARS)
    return " ".join(re.sub(r"<[^>]*>", " ", text).split())[:MESSAGE_CHARS]


def resolve(call: Call, url: str, *, pinned: bool = False) -> Resolved:
    """Follow the redirects of a HEAD request, the guards at every hop, and keep its headers.

    Parameters
    ----------
    call : Call
        Bounds and network numbers of the requests.
    url : str
        Address to follow.
    pinned : bool, optional
        The file has a pinned SHA-256, which allows http. Set in `data.http.download`.

    Returns
    -------
    Resolved
        Final address and its headers.

    Raises
    ------
    DataError
        When there are too many redirects.
    """
    session = _session()
    try:
        guard_url(call, url, pinned=pinned)
        current, etag, modified, length = url, None, None, None
        redirects = network_of(call).redirects
        for hop in range(redirects + 1):
            resp = _send(
                session,
                call,
                "HEAD",
                current,
                pinned=pinned,
                follow=False,
                redirected=hop > 0,
            )
            etag = resp.headers.get("ETag") or etag
            modified = resp.headers.get("Last-Modified") or modified
            size = resp.headers.get("Content-Length")
            length = int(size) if size and size.isdigit() else length
            target = resp.headers.get("Location")
            resp.close()
            if resp.status_code not in REDIRECT_STATUSES or not target:
                return Resolved(current, etag, modified, length)
            if hop >= redirects:
                break
            current = urljoin(current, target)
            guard_url(call, current, pinned=pinned, check_signatures=False)
        raise DataError(
            f"too many redirects for {url} (more than {redirects}). Check the URL", code="E205"
        )
    finally:
        session.close()


def download(call: Call, url: str, path: Path | str, sha256: str | None = None) -> Fetched:
    """Download a URL to `path`: atomic, under the byte ceiling, and checked against `sha256`.

    Parameters
    ----------
    call : Call
        Bounds and network numbers of the download.
    url : str
        Address of the file.
    path : Path | str
        File to write.
    sha256 : str | None, optional
        Expected digest, None for no check.

    Returns
    -------
    Fetched
        File written and what the server said.

    Raises
    ------
    DataError
        When the transfer fails or the digest differs.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    final = resolve(call, url, pinned=bool(sha256))
    partial = target.with_name(f".{target.name}.{os.getpid()}.part")
    ceiling = call.bounds.max_download_bytes
    asked = network_of(call).largest_download
    if asked is not None:
        ceiling = min(ceiling, asked)
    session = _session()
    try:
        resp = _send(
            session,
            call,
            "GET",
            final.url,
            pinned=bool(sha256),
            follow=False,
            redirected=final.url != url,
            stream=True,
        )
        try:
            if not 200 <= resp.status_code < 300:
                raise DataError(
                    f"HTTP GET {url} failed: status {resp.status_code}. Check the URL",
                    code="E205",
                )
            digest, total = hashlib.sha256(), 0
            size = int(resp.headers.get("Content-Length") or 0)
            try:
                with partial.open("wb") as sink:
                    for chunk in resp.iter_content(chunk_size=CHUNK):
                        total += len(chunk)
                        if total > ceiling:
                            raise ConfigError(
                                f"download of {url} exceeded the byte ceiling ({ceiling} bytes). "
                                "Raise [data.network] largest_download, or max_download_bytes "
                                "in the bounds of the call",
                                code="E107",
                            )
                        sink.write(chunk)
                        digest.update(chunk)
                        of = f" of {size / 1e6:.0f}" if size else ""
                        count(total, size, f"{total / 1e6:.0f}{of} MB")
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
        words = first_words(partial, headers.get("Content-Type"))
        partial.unlink(missing_ok=True)
        raise DataError(
            f"{target.name} downloaded from {url} hashes to {found}, and the config pins sha256 "
            f"{sha256} for it. Nothing was kept. Check the pin or the URL"
            + (f". The answer starts with: {words}" if words else ""),
            code="E203",
        )
    partial.replace(target)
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
