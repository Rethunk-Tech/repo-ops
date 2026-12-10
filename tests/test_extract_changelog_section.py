from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "scripts" / "extract_changelog_section.sh"


def _extract(
    tmp_path: Path, version: str, changelog_text: str
) -> tuple[subprocess.CompletedProcess[str], str]:
    changelog = tmp_path / "CHANGELOG.md"
    output = tmp_path / "release-notes.md"
    changelog.write_text(changelog_text, encoding="utf-8")
    result = subprocess.run(
        [str(SCRIPT), version, str(changelog), str(output)],
        capture_output=True,
        text=True,
        check=False,
    )
    return result, output.read_text(encoding="utf-8")


def test_extracts_dated_section(tmp_path: Path) -> None:
    result, notes = _extract(
        tmp_path,
        "1.2.3",
        """# Changelog

## [1.2.3] - 2026-01-01

- Added the release feature.

## [1.2.2] - 2025-12-01

- Fixed an earlier issue.
""",
    )

    assert result.returncode == 0
    assert notes.strip() == "- Added the release feature."


@pytest.mark.parametrize(
    ("version", "changelog_text", "blank_ok"),
    [
        ("9.9.9", "## [1.2.3] - 2026-01-01\n\n- Existing release.\n", False),
        ("1.2.3", "## [1.2.3] - 2026-01-01\n\n   \n## [1.2.2] - 2025-12-01\n", True),
        ("1.2.3", "## [1x2x3]\n\n- Wrong release notes.\n", False),
    ],
    ids=["missing-section", "empty-section", "near-match-heading"],
)
def test_bad_section_fails_closed(
    tmp_path: Path, version: str, changelog_text: str, blank_ok: bool
) -> None:
    result, notes = _extract(tmp_path, version, changelog_text)

    assert result.returncode != 0
    assert (notes.strip() if blank_ok else notes) == ""
