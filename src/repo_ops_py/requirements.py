"""Shared requirements.txt parsing helpers."""

from __future__ import annotations

import re


def normalize_requirement_name(name: str) -> str:
    return name.lower().replace("_", "-").replace(".", "-")


def parse_requirements_lines(text: str) -> dict[str, str]:
    versions: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or line.startswith("-"):
            continue
        m = re.match(r"^([A-Za-z0-9_.-]+)(?:\[[^\]]*\])?\s*==\s*([^;\s]+)", line)
        if m:
            versions[normalize_requirement_name(m.group(1))] = m.group(2)
    return versions
