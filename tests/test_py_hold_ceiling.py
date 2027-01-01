"""A held uv/pdm package blocked by its manifest bound advances to its hold ceiling."""

from __future__ import annotations

import shutil
import subprocess
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

from repo_ops_core.holds import HoldRule, clear_hold_caches
from repo_ops_models import Change
from repo_ops_py import uv_lock
from repo_ops_py.direct_requirements import (
    bumped_requirement,
    direct_dependencies,
    requirement_satisfied,
)
from repo_ops_py.uv_lock import apply_uv_lock

_RULE = HoldRule(package="httpx", max_version="0.27", ecosystem="py")
_RELEASES = ["0.25.2", "0.27.0", "0.27.2", "0.28.0", "0.28.1", "0.28.2rc1"]


def _ws(path: Path, make_workspace):
    return make_workspace(path, ecosystem="py", manager="uv", label="demo")


def test_held_package_is_retargeted_to_the_highest_release_within_the_ceiling(
    tmp_path: Path, make_workspace
) -> None:
    clear_hold_caches()
    with (
        patch("repo_ops_core.holds._global_holds_cached", return_value=(_RULE,)),
        patch("repo_ops_py.holds.pypi_releases", return_value=_RELEASES),
        patch.object(uv_lock, "pypi_latest", return_value="0.28.1"),
        patch.object(uv_lock, "direct_dependencies", return_value={"httpx": "<0.26"}),
        patch.object(uv_lock, "_uv_lock_versions", return_value={"httpx": "0.25.2"}),
    ):
        changes = uv_lock._uv_latest_direct_changes(_ws(tmp_path, make_workspace))
    assert changes == [Change("httpx", "0.25.2", "0.27.2")]


def test_missing_latest_version_skips_direct_dependency(tmp_path: Path, make_workspace) -> None:
    with (
        patch.object(uv_lock, "pypi_latest", return_value=None),
        patch.object(uv_lock, "direct_dependencies", return_value={"httpx": "<0.26"}),
        patch.object(uv_lock, "_uv_lock_versions", return_value={"httpx": "0.25.2"}),
    ):
        changes = uv_lock._uv_latest_direct_changes(_ws(tmp_path, make_workspace))
    assert changes == []


def test_bumped_requirement_under_a_hold_keeps_the_ceiling() -> None:
    assert bumped_requirement("<0.26", "0.27.2", _RULE) == ">=0.27.2,<=0.27.999999"
    assert bumped_requirement("<0.26", "0.28.1") == ">=0.28.1"


def test_bumped_requirement_keeps_the_marker_and_extras() -> None:
    assert (
        bumped_requirement('<24 ; python_version >= "3.12"', "26.3")
        == '>=26.3 ; python_version >= "3.12"'
    )
    assert bumped_requirement("[http2]<0.26", "0.28.1") == "[http2]>=0.28.1"


def test_bumped_requirement_keeps_the_compatible_release_width() -> None:
    assert bumped_requirement("~=1.4", "2.0.3") == "~=2.0"
    assert bumped_requirement("~=1.4.2", "2.0.3") == "~=2.0.3"
    assert bumped_requirement("~=1.4", "2") == "~=2.0"


def test_direct_dependencies_reads_project_list(tmp_path: Path, make_workspace) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\ndependencies = ["httpx[http2]>=0.27 ; python_version >= \'3.9\'", "bare", 3]\n'
    )
    deps = direct_dependencies(_ws(tmp_path, make_workspace))
    assert deps == {
        "httpx": "[http2]>=0.27 ; python_version >= '3.9'",
        "bare": "",
    }


def test_bumped_requirement_keeps_caret_tilde_and_exact_operators() -> None:
    assert bumped_requirement("^1.2", "2.0.0") == "^2.0.0"
    assert bumped_requirement("~1.2", "1.3.1") == "~1.3.1"
    assert bumped_requirement("==1.2", "1.3.1") == "==1.3.1"


def test_url_and_wildcard_requirements_are_not_bumped() -> None:
    assert requirement_satisfied("2.0.0", "@ https://example.com/bar-1.0-py3-none-any.whl")
    assert requirement_satisfied("1.2.5", "==1.2.*")
    assert not requirement_satisfied("1.3.0", "==1.2.*")


def _idna_wheel(dest: Path, version: str) -> None:
    info = f"idna-{version}.dist-info"
    with zipfile.ZipFile(dest / f"idna-{version}-py3-none-any.whl", "w") as zf:
        zf.writestr("idna/__init__.py", "")
        zf.writestr(f"{info}/METADATA", f"Metadata-Version: 2.1\nName: idna\nVersion: {version}\n")
        zf.writestr(
            f"{info}/WHEEL",
            "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        zf.writestr(f"{info}/RECORD", "")


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv not on PATH")
def test_capped_dev_dependency_moves_and_stays_in_its_group(
    tmp_path: Path, make_workspace
) -> None:
    """A ``<N`` cap on a development dependency is raised, and the pin stays in that group."""
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    _idna_wheel(wheels, "3.6")
    _idna_wheel(wheels, "3.22")
    proj = tmp_path / "proj"
    proj.mkdir()
    manifest = proj / "pyproject.toml"
    manifest.write_text(
        '[project]\nname = "fx"\nversion = "0"\nrequires-python = ">=3.12"\n'
        "dependencies = []\n\n"
        '[dependency-groups]\ndev = ["idna>=3.5,<3.7"]\n\n'
        '[tool.uv]\nfind-links = ["../wheels"]\nno-index = true\npackage = false\n'
    )
    subprocess.run(["uv", "lock", "-q"], cwd=proj, check=True, capture_output=True)
    ws = _ws(proj, make_workspace)
    with patch("repo_ops_py.uv_lock.pypi_latest", return_value="3.22"):
        assert apply_uv_lock(ws) == []
    text = manifest.read_text()
    project_table, groups_table = text.split("[dependency-groups]", 1)
    assert "idna" not in project_table
    assert "idna>=3.22" in groups_table
