"""One place that runs the ``gh`` CLI and absorbs its launch failures."""

from __future__ import annotations

import subprocess


def run_gh_checked(
    args: list[str], *, timeout: float, stdin: str | None = None
) -> tuple[subprocess.CompletedProcess[str] | None, str]:
    """Run ``gh *args``; (None, reason) when gh cannot be launched or times out.

    A non-zero exit is returned for the caller to read.
    """
    try:
        proc = subprocess.run(
            ["gh", *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            input=stdin,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return None, f"gh timed out after {timeout:g}s"
    except OSError as exc:
        return None, f"gh failed to start: {exc}"
    return proc, ""


def run_gh(
    args: list[str], *, timeout: float, stdin: str | None = None
) -> subprocess.CompletedProcess[str] | None:
    """:func:`run_gh_checked` without the reason."""
    return run_gh_checked(args, timeout=timeout, stdin=stdin)[0]
