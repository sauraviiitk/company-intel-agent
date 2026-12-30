"""Outbound HTTP with retries, and the guard that keeps Sheet input off private networks.

The Sheet is editable by strangers, so a "website" is untrusted input: without this check a row
containing http://169.254.169.254 would make our server fetch its own cloud metadata.
"""

import ipaddress
import random
import re
import socket
import time
from functools import lru_cache
from urllib.parse import urljoin, urlsplit

import httpx

from app.config import get_settings

HOST_RE = re.compile(r"^(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{1,62}$")


class UnsafeURL(ValueError):
    pass


def normalize_domain(website: str) -> str:
    """'https://www.Acme.com/about' -> 'acme.com'. Raises ValueError if it isn't a public host."""
    raw = website.strip().lower()
    if not raw:
        return ""
    try:
        host = urlsplit(raw if "://" in raw else f"https://{raw}").hostname or ""
        host = host.rstrip(".").encode("idna").decode()
    except (UnicodeError, ValueError):
        host = ""
    host = host.removeprefix("www.")
    if not HOST_RE.match(host):
        raise ValueError(f"'{website.strip()[:80]}' is not a valid website")
    return host


@lru_cache(maxsize=2048)
def _is_public(host: str, _bucket: int) -> bool:
    try:
        infos = socket.getaddrinfo(host, None)
    except (OSError, UnicodeError):
        return False
    return bool(infos) and all(ipaddress.ip_address(i[4][0]).is_global for i in infos)


def is_public_host(host: str) -> bool:
    if get_settings().allow_private_hosts:
        return True
    return _is_public(host, int(time.time() // 300))  # re-resolve every five minutes


def check_url(url: str) -> None:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise UnsafeURL(f"unsupported URL: {url[:100]}")
    if not is_public_host(parts.hostname):
        raise UnsafeURL(f"{parts.hostname} does not resolve to a public address")


def get(url: str, *, params=None, headers=None, tries: int = 3) -> httpx.Response:
    """GET a fixed, trusted API host. Retries timeouts, 429s and 5xx with backoff."""
    headers = {"User-Agent": get_settings().user_agent, **(headers or {})}
    for attempt in range(1, tries + 1):
        try:
            response = httpx.get(
                url, params=params, headers=headers, timeout=20, follow_redirects=True
            )
            if response.status_code != 429 and response.status_code < 500:
                return response
            error: Exception = httpx.HTTPStatusError(
                f"HTTP {response.status_code}", request=response.request, response=response
            )
        except httpx.TransportError as exc:
            error = exc
        if attempt == tries:
            raise error
        time.sleep(2 ** (attempt - 1) + random.random())
    raise AssertionError("unreachable")


def get_untrusted(url: str) -> httpx.Response:
    """GET a user-supplied host, re-checking the address on every redirect hop."""
    for _ in range(5):
        check_url(url)
        response = httpx.get(url, headers={"User-Agent": get_settings().user_agent}, timeout=15)
        if not response.has_redirect_location:
            return response
        url = urljoin(url, response.headers["location"])
    raise UnsafeURL("too many redirects")
