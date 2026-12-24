"""Stdlib HTTP fetch with an enforced scheme allowlist.

Registry URLs are not always ours: an OCI ``WWW-Authenticate`` challenge names
its own token realm, so the URL that gets opened comes off the wire. Every
outbound open goes through :func:`open_url`, which refuses anything that is not
http/https before urllib can turn ``file:``/``ftp:`` into a local read, and
holds that refusal across redirects — urllib copies every request header but
``content-*`` onto a redirect target, so an ``Authorization`` header must not
follow a registry's redirect to another origin.
"""

from __future__ import annotations

import http.client
import io
import json
import threading
import urllib.parse
import urllib.request
import urllib.response
from typing import IO, Any, cast

ALLOWED_SCHEMES = frozenset({"http", "https"})


class UnsupportedScheme(ValueError):
    """Raised when a URL's scheme is outside :data:`ALLOWED_SCHEMES`."""


def _check_url(url: str, allowed_host: str | None) -> None:
    parsed = urllib.parse.urlparse(url)
    scheme = parsed.scheme.lower()
    if allowed_host is not None:
        if scheme != "https":
            raise UnsupportedScheme(f"refusing to open {scheme or 'scheme-less'} URL: {url}")
        host = (parsed.hostname or "").lower()
        if host != allowed_host.lower():
            raise UnsupportedScheme(f"refusing to open host {host or 'empty'}: {url}")
    elif scheme not in ALLOWED_SCHEMES:
        raise UnsupportedScheme(f"refusing to open {scheme or 'scheme-less'} URL: {url}")


class _GuardedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Re-apply the allowlist to every hop and drop credentials on origin change."""

    def __init__(self, allowed_host: str | None) -> None:
        self._allowed_host = allowed_host

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        allowed_host = getattr(req, "_repo_ops_allowed_host", self._allowed_host)
        _check_url(newurl, allowed_host)
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is None:
            return None
        new._repo_ops_allowed_host = allowed_host  # type: ignore[attr-defined]  # redirects re-check the host off the request
        old = urllib.parse.urlsplit(req.full_url)
        hop = urllib.parse.urlsplit(newurl)
        if (old.scheme.lower(), old.hostname, old.port) != (
            hop.scheme.lower(),
            hop.hostname,
            hop.port,
        ):
            new.remove_header("Authorization")
        return new


_POOL_LOCK = threading.Lock()
_CONNECTIONS: dict[tuple[str, str, int], list[http.client.HTTPConnection]] = {}


class _PooledResponse(io.BufferedIOBase):
    def __init__(self, response: http.client.HTTPResponse, connection: http.client.HTTPConnection):
        self._response = response
        self._connection = connection
        self._closed = False

    def read(self, *args: Any) -> bytes:
        return self._response.read(*args)

    def read1(self, size: int = -1) -> bytes:
        return self._response.read1(size)

    def readline(self, size: int | None = -1, /) -> bytes:
        return self._response.readline(-1 if size is None else size)

    def readinto(self, buffer: Any) -> int:
        return self._response.readinto(buffer)

    def readable(self) -> bool:
        return self._response.readable()

    @property
    def closed(self) -> bool:
        return self._closed

    def __getattr__(self, name: str) -> Any:
        return getattr(self._response, name)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        reusable = self._response.isclosed() and not self._response.will_close
        self._response.close()
        if reusable:
            key = self._connection._repo_ops_pool_key  # type: ignore[attr-defined]  # set where the connection is opened
            with _POOL_LOCK:
                _CONNECTIONS.setdefault(key, []).append(self._connection)
        else:
            self._connection.close()


class _PooledHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req: urllib.request.Request) -> Any:
        return self._open(req, "http")

    def _open(self, req: urllib.request.Request, scheme: str) -> Any:
        parsed = urllib.parse.urlsplit(req.full_url)
        host = parsed.hostname or ""
        port = parsed.port or (443 if scheme == "https" else 80)
        key = (scheme, host.lower(), port)
        with _POOL_LOCK:
            connection = _CONNECTIONS.get(key, []).pop() if _CONNECTIONS.get(key) else None
        cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
        for attempt in range(2):
            if connection is None:
                connection = cls(host, port, timeout=getattr(req, "_timeout", None))
                connection._repo_ops_pool_key = key  # type: ignore[attr-defined]  # read back when the response closes
            elif connection.sock is not None:
                connection.sock.settimeout(getattr(req, "_timeout", None))
            headers = dict(req.headers)
            headers.update(req.unredirected_hdrs)
            try:
                connection.request(req.get_method(), req.selector, req.data, headers)
                response = connection.getresponse()
                pooled = _PooledResponse(response, connection)
                # BufferedIOBase is a binary stream, though not typed as IO[bytes].
                return urllib.response.addinfourl(
                    cast(IO[bytes], pooled), response.headers, req.full_url, response.status
                )
            except (OSError, http.client.HTTPException):
                connection.close()
                connection = None
                if attempt:
                    raise
        raise OSError("HTTP connection failed")


class _PooledHTTPSHandler(_PooledHTTPHandler, urllib.request.HTTPSHandler):
    def https_open(self, req: urllib.request.Request) -> Any:
        return self._open(req, "https")


_OPENER = urllib.request.build_opener(
    _PooledHTTPHandler(), _PooledHTTPSHandler(), _GuardedRedirectHandler(None)
)


def open_url(
    url: str,
    *,
    timeout: float,
    headers: dict[str, str] | None = None,
    method: str | None = None,
    allowed_host: str | None = None,
) -> Any:
    """Open *url* over http/https and return the urllib response.

    Raises :class:`UnsupportedScheme` (a ``ValueError``) for any other scheme,
    before the request is built, and for any redirect hop that leaves the
    allowed scheme (or, with *allowed_host*, the allowed https host). When
    *allowed_host* is set the URL must be https and its hostname must match
    (case-insensitive). An ``Authorization`` header is dropped on a hop that
    changes origin. Everything else behaves as ``urllib.request.urlopen``,
    including raising ``urllib.error.HTTPError`` for a non-2xx status.
    """
    _check_url(url, allowed_host)
    request = urllib.request.Request(url, headers=headers or {}, method=method)  # noqa: S310 - scheme checked by _check_url
    request._repo_ops_allowed_host = allowed_host  # type: ignore[attr-defined]  # read by the redirect handler
    request._timeout = timeout  # type: ignore[attr-defined]  # read by the pooled handler
    return _OPENER.open(request, timeout=timeout)


def get_json(
    url: str,
    *,
    timeout: float,
    headers: dict[str, str] | None = None,
    allowed_host: str | None = None,
) -> Any:
    """GET *url* through :func:`open_url` and decode the body as JSON.

    Raises ``OSError`` (``HTTPError`` for a non-2xx status) or ``ValueError``.
    """
    with open_url(url, timeout=timeout, headers=headers, allowed_host=allowed_host) as response:
        return json.loads(response.read().decode("utf-8"))
