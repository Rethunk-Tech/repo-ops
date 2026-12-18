"""Duplicate stdout/stderr to a log file (pipefail-safe automation)."""

from __future__ import annotations

import contextlib
import os
import re
import sys
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import IO

_SECRET_RES = (
    re.compile(
        r"-----BEGIN [^\r\n-]*PRIVATE KEY-----.*?-----END [^\r\n-]*PRIVATE KEY-----",
        re.DOTALL,
    ),
    re.compile(r"(?i)(authorization:\s*).+"),
    re.compile(r"(?i)\b(bearer\s+)\S+"),
    re.compile(r"(?i)\b(basic\s+)[A-Za-z0-9+/=]+"),
    re.compile(r"\bnpm_[A-Za-z0-9]{10,}"),
    re.compile(r"\b(?:gh[oprsu]_|github_pat_)[A-Za-z0-9_]{20,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}"),
    re.compile(r"(?i)((?:password|secret|token|api[_-]?key)[=:]\s*)\S+"),
)


def redact_secrets(text: str) -> str:
    """Replace known credential patterns so apply transcripts stay shareable."""
    out = text
    for pat in _SECRET_RES:
        out = pat.sub(r"\1***" if pat.groups else "***", out)
    return out


class _TeeIO:
    """Write-through wrapper that mirrors bytes to a log file."""

    def __init__(self, stream: IO[str], log_file: IO[str]) -> None:
        self._stream = stream
        self._log = log_file

    def write(self, data: str) -> int:
        if not data:
            return 0
        safe = redact_secrets(data)
        self._stream.write(safe)
        self._log.write(safe)
        return len(data)

    def flush(self) -> None:
        self._stream.flush()
        self._log.flush()

    def fileno(self) -> int:
        return self._stream.fileno()

    def __getattr__(self, name: str) -> object:
        return getattr(self._stream, name)


@contextmanager
def tee_stdout_stderr(log_path: Path) -> Generator[None]:
    """Mirror sys.stdout and sys.stderr to log_path for the context duration."""
    log_path = Path(log_path)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="") as log_file:
        out_tee = _TeeIO(sys.stdout, log_file)
        err_tee = _TeeIO(sys.stderr, log_file)
        prev_out, prev_err = sys.stdout, sys.stderr
        sys.stdout, sys.stderr = out_tee, err_tee
        try:
            yield
        finally:
            sys.stdout, sys.stderr = prev_out, prev_err
            for tee in (out_tee, err_tee):
                with contextlib.suppress(Exception):
                    tee.flush()
