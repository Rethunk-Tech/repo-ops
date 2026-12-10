"""Fixed-width column formatting for human-readable CLI tables."""

from __future__ import annotations

from collections.abc import Iterable


def column_width(values: Iterable[str], header: str) -> int:
    """Minimum width for a column from header label and cell values."""
    return max([len(header), *(len(v) for v in values)])


def format_cell(text: str, width: int) -> str:
    """Left-justify text to an exact column width, truncating with a single ellipsis."""
    if width <= 0:
        return ""
    if len(text) > width:
        text = "…" if width == 1 else text[: width - 1] + "…"
    return text.ljust(width)
