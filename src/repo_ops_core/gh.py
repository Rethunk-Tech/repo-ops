"""One place that runs the ``gh`` CLI and absorbs its launch failures."""

from __future__ import annotations

import email.utils
import re
import subprocess
import time


def _retry_after(output: str) -> float:
    match = re.search(r"(?im)^retry-after:\s*(\S+)", output)
    if not match:
        return 0
    value = match.group(1)
    try:
        return max(0, float(value))
    except ValueError:
        try:
            when = email.utils.parsedate_to_datetime(value)
        except (TypeError, ValueError, OverflowError):
            return 0
        return max(0, when.timestamp() - time.time())


def run_gh_checked(
    args: list[str], *, timeout: float, stdin: str | None = None
) -> tuple[subprocess.CompletedProcess[str] | None, str]:
    """Run ``gh *args``; (None, reason) when gh cannot be launched or times out.

    A non-zero exit is returned for the caller to read.
    """
    for attempt in range(2):
        try:
            proc = subprocess.run(
                ["gh", *args],
                capture_output=True,
                text=True,
                errors="replace",
                timeout=timeout,
                input=stdin,
                check=False,
            )
        except subprocess.TimeoutExpired:
            if attempt == 0:
                continue
            return None, f"gh timed out after {timeout:g}s"
        except OSError as exc:
            return None, f"gh failed to start: {exc}"
        output = f"{proc.stdout}\n{proc.stderr}"
        if attempt == 0 and re.search(
            r"\bHTTP\s+(?:403|429)\b|\(HTTP\s+(?:403|429)\)", output, re.IGNORECASE
        ):
            if delay := _retry_after(output):
                time.sleep(delay)
            continue
        return proc, ""
    raise AssertionError("unreachable")


def run_gh(
    args: list[str], *, timeout: float, stdin: str | None = None
) -> subprocess.CompletedProcess[str] | None:
    """:func:`run_gh_checked` without the reason."""
    return run_gh_checked(args, timeout=timeout, stdin=stdin)[0]
