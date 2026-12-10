"""urllib response/error doubles shared by the container registry tests."""

from __future__ import annotations

import urllib.error
from typing import Any
from unittest.mock import MagicMock


def make_http_response(
    body: bytes = b"{}", status: int = 200, headers: dict[str, str] | None = None
) -> MagicMock:
    """A mock for the ``urllib.request.urlopen`` context manager."""
    resp = MagicMock()
    resp.read.return_value = body
    resp.status = status
    resp.headers = MagicMock()
    resp.headers.get = lambda h, d="": (headers or {}).get(h, d)
    resp.__enter__ = lambda s: s
    resp.__exit__ = MagicMock(return_value=False)
    return resp


def make_http_error(
    code: int, headers: dict[str, str] | None = None, url: str = "http://x"
) -> urllib.error.HTTPError:
    hdrs: Any = MagicMock()
    hdrs.get = lambda h, d="": (headers or {}).get(h, d)
    return urllib.error.HTTPError(url=url, code=code, msg="", hdrs=hdrs, fp=None)
