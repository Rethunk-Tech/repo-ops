"""configure_logging and -v."""

from __future__ import annotations

import logging

import repo_ops_core.process as proc_mod


def test_configure_logging_enables_debug_and_verbose(monkeypatch):
    """configure_logging enables debug logs and subprocess echo."""
    root_logger = logging.getLogger()
    previous_level = root_logger.level
    monkeypatch.setattr(proc_mod, "VERBOSE", False)
    proc_mod.configure_logging()
    assert root_logger.level == logging.DEBUG
    assert proc_mod.VERBOSE is True
    root_logger.setLevel(previous_level)
    monkeypatch.setattr(proc_mod, "VERBOSE", False)
