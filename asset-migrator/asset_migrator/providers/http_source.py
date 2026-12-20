"""Guarded HTTPS GET, used for authorized imports and destination checks.

Every hop must be HTTPS on port 443, on an approved host, resolving only to
public addresses. The connection is made to the address that was checked, so
a second DNS answer cannot redirect it. Access refusals are final: they are
reported, never worked around.
"""

from __future__ import annotations

import ipaddress
import socket
import threading
import time
from dataclasses import dataclass
from typing import Callable
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

from .. import __version__
from ..config import LimitConfig, host_allowed
from ..models import MigratorError

MAX_REDIRECTS = 4
BLOCK_LIMIT = 3  # stop asking a host after this many refusals in a row
TRANSIENT = {408, 425, 429, 500, 502, 503, 504}
Resolver = Callable[[str], list[str]]


class FetchError(MigratorError):
    def __init__(self, message: str, *, blocked: bool = False, transient: bool = False):
        super().__init__(message)
        self.blocked, self.transient = blocked, transient


@dataclass
class Fetched:
    data: bytes
    content_type: str


def system_resolver(host: str) -> list[str]:
    return list({info[4][0] for info in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)})


def public_address(host: str, resolver: Resolver) -> str:
    """One checked address for host. Refused if any answer is not public."""
    try:
        addresses = resolver(host)
    except OSError:
        raise FetchError(f"{host} could not be found.", transient=True) from None
    if not addresses:
        raise FetchError(f"{host} could not be found.", transient=True)
    for address in addresses:
        ip = ipaddress.ip_address(address.split("%")[0])
        mapped = getattr(ip, "ipv4_mapped", None) or getattr(ip, "sixtofour", None)
        if not ip.is_global or ip.is_multicast or (mapped and not mapped.is_global):
            raise FetchError(f"{host} points to a private network address, so it was refused.")
    return sorted(addresses, key=lambda a: (":" in a, a))[0]  # prefer IPv4


class HttpFetcher:
    def __init__(self, limits: LimitConfig, *, transport: httpx.BaseTransport | None = None,
                 resolver: Resolver = system_resolver, sleep: Callable[[float], None] = time.sleep):
        self.limits, self.resolver, self.sleep = limits, resolver, sleep
        self._client = httpx.Client(
            transport=transport, follow_redirects=False, trust_env=False,
            timeout=httpx.Timeout(limits.timeout_seconds),
            headers={"User-Agent": f"asset-migrator/{__version__}", "Accept": "image/*",
                     "Accept-Encoding": "identity"})
        self._lock = threading.Lock()
        self._refusals: dict[str, int] = {}

    def close(self) -> None:
        self._client.close()

    def get(self, url: str, allowed_hosts: list[str]) -> Fetched:
        host = urlsplit(url).hostname or ""
        with self._lock:
            if self._refusals.get(host, 0) >= BLOCK_LIMIT:
                raise FetchError(f"Skipped: {host} refused earlier requests in this session.",
                                 blocked=True)
        for attempt in range(self.limits.retries + 1):
            try:
                result = self._follow(url, allowed_hosts)
            except FetchError as exc:
                if exc.blocked:
                    with self._lock:
                        self._refusals[host] = self._refusals.get(host, 0) + 1
                if not exc.transient or attempt == self.limits.retries:
                    raise
                self.sleep(min(2 ** attempt, 10))
            else:
                with self._lock:
                    self._refusals[host] = 0
                return result
        raise AssertionError("unreachable")

    def _follow(self, url: str, allowed_hosts: list[str]) -> Fetched:
        deadline = time.monotonic() + self.limits.download_deadline_seconds
        for _ in range(MAX_REDIRECTS + 1):
            result = self._request(url, allowed_hosts, deadline)
            if isinstance(result, Fetched):
                return result
            url = urljoin(url, result)
        raise FetchError("The address redirects too many times.")

    def _request(self, url: str, allowed_hosts: list[str], deadline: float) -> Fetched | str:
        try:
            parts = urlsplit(url)
            host, port = parts.hostname or "", parts.port
        except ValueError:
            raise FetchError("The address is not valid.") from None
        if parts.scheme != "https" or port not in (None, 443):
            raise FetchError("Only standard https:// addresses can be downloaded.")
        if "@" in parts.netloc:
            raise FetchError("The address contains login details, so it was refused.")
        if not host_allowed(host, allowed_hosts):
            raise FetchError(f"{host} is not an approved host.")
        address = public_address(host, self.resolver)
        netloc = f"[{address}]" if ":" in address else address
        target = urlunsplit(("https", netloc, parts.path or "/", parts.query, ""))
        try:
            with self._client.stream("GET", target, headers={"Host": host},
                                     extensions={"sni_hostname": host}) as response:
                return self._read(response, deadline)
        except httpx.TimeoutException:
            raise FetchError(f"{host} took too long to answer.", transient=True) from None
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            raise FetchError(f"Connection to {host} failed ({type(exc).__name__}).",
                             transient=isinstance(exc, httpx.TransportError)) from None

    def _read(self, response: httpx.Response, deadline: float) -> Fetched | str:
        status = response.status_code
        if status in (301, 302, 303, 307, 308):
            location = response.headers.get("location")
            if not location:
                raise FetchError("The server sent a redirect without an address.")
            return location
        if status in (401, 403, 451) or response.headers.get("cf-mitigated"):
            raise FetchError(f"Access refused by the server (HTTP {status}). "
                             "Supply the image as a local file.", blocked=True)
        if status in (404, 410):
            raise FetchError(f"The image is not at this address (HTTP {status}).")
        if status != 200:
            raise FetchError(f"Unexpected answer from the server (HTTP {status}).",
                             transient=status in TRANSIENT)
        limit, chunks, size = self.limits.max_image_bytes, [], 0
        if int(response.headers.get("content-length") or 0) > limit:
            raise FetchError(f"The file is larger than {limit:,} bytes.")
        for chunk in response.iter_bytes():
            size += len(chunk)
            if size > limit:
                raise FetchError(f"The file is larger than {limit:,} bytes.")
            if time.monotonic() > deadline:
                raise FetchError("The download took too long.")
            chunks.append(chunk)
        return Fetched(b"".join(chunks), response.headers.get("content-type", ""))
