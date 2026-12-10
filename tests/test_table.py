"""Tests for shared CLI table formatting."""

from __future__ import annotations

from repo_ops_core.table import column_width, format_cell, truncate_cell


def test_column_width_includes_header():
    assert column_width(["ab", "xyz"], "project") == len("project")


def test_format_cell_right_align_and_truncate():
    assert format_cell("42", 5, align="right") == "   42"
    assert format_cell("toolong", 4) == "too…"


def test_truncate_cell_tiny_widths_and_column_cap():
    assert truncate_cell("ab", 0) == ""
    assert truncate_cell("ab", 1) == "…"
    assert column_width(["abcdef"], "h", cap=3) == 3
