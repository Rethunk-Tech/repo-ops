"""One place that runs the ``gh`` CLI and absorbs its launch failures."""

from __future__ import annotations

import subprocess


def run_gh(args: list[str], *, timeout: float) -> subprocess.CompletedProcess[str] | None:
    """Run ``gh *args``; None when gh cannot be launched or times out.

    A non-zero exit is returned for the caller to read.
    """
    try:
        return subprocess.run(
            ["gh", *args], capture_output=True, text=True, timeout=timeout, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
