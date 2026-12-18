"""Container image pin hold enforcement."""

from pathlib import Path
from unittest.mock import patch

import pytest
from _helpers import write_global_hold

from repo_ops_container import container

pytestmark = pytest.mark.usefixtures("isolated_hold_config")


_DEFAULT_HOLD = {
    "package": "docker.io/library/node",
    "max_version": "1.4",
    "ecosystem": "container",
}


def _write_global_hold(tmp_path: Path, **overrides: str) -> None:
    write_global_hold(tmp_path, **{**_DEFAULT_HOLD, **overrides})


def _dockerfile(tmp_path, ref: str = "1.0.0", image: str = "docker.io/library/node") -> object:
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text(
        f"FROM {image}:{ref}\n",
        encoding="utf-8",
    )
    return dockerfile


def test_check_container_surfaces_clamp_when_upstream_latest_exceeds_ceiling(
    tmp_path,
    make_workspace,
) -> None:
    _dockerfile(tmp_path, ref="1.5.0")
    ws = make_workspace(tmp_path, ecosystem="container", manager="container", label="repo")
    _write_global_hold(tmp_path)

    with patch.object(
        container,
        "_fetch_tags",
        return_value=["1.0.0", "1.4.0", "1.5.0", "1.6.0"],
    ):
        changes = container.check_container(ws)

    assert len(changes) == 1
    assert changes[0].name == "docker.io/library/node:1.5.0"
    assert changes[0].from_ver == "1.5.0"
    assert changes[0].to == "1.4.0"


def test_resolve_container_hold_short_name_matches_canonical_image(
    tmp_path, make_workspace
) -> None:
    _write_global_hold(tmp_path, package="nginx")
    ws = make_workspace(tmp_path, ecosystem="container", manager="container", label="repo")
    rule = container._resolve_container_hold(ws, "docker.io/library/nginx")
    assert rule is not None
    assert rule.package == "nginx"


def test_check_container_matches_fully_qualified_hold_for_short_image(
    tmp_path,
    make_workspace,
) -> None:
    _dockerfile(tmp_path, ref="1.5.0", image="node")
    ws = make_workspace(tmp_path, ecosystem="container", manager="container", label="repo")
    _write_global_hold(tmp_path)

    with patch.object(
        container,
        "_fetch_tags",
        return_value=["1.0.0", "1.4.0", "1.5.0"],
    ):
        changes = container.check_container(ws)

    assert len(changes) == 1
    assert changes[0].name == "node:1.5.0"
    assert changes[0].from_ver == "1.5.0"
    assert changes[0].to == "1.4.0"


def test_check_container_filters_digest_refresh_above_ceiling(
    tmp_path, monkeypatch, make_workspace
) -> None:
    digest = "a" * 64
    _dockerfile(tmp_path, ref=f"1.5.0@sha256:{digest}")
    ws = make_workspace(tmp_path, ecosystem="container", manager="container", label="repo")
    _write_global_hold(tmp_path)

    with (
        patch.object(container, "_fetch_tags", return_value=["1.5.0"]),
        patch.object(
            container,
            "_fetch_manifest_digest",
            return_value=f"sha256:{'b' * 64}",
        ),
    ):
        assert container.check_container(ws) == []


def test_apply_container_raises_when_no_tag_satisfies_ceiling(tmp_path, make_workspace) -> None:
    _dockerfile(tmp_path, ref="1.5.0")
    ws = make_workspace(tmp_path, ecosystem="container", manager="container", label="repo")
    _write_global_hold(tmp_path)

    with (
        patch.object(
            container,
            "_fetch_tags",
            return_value=["1.5.0", "1.6.0"],
        ),
        pytest.raises(
            RuntimeError,
            match=r"hold: failed to clamp docker\.io/library/node back to <=1\.4 \(container\)",
        ),
    ):
        container.apply_container(ws)


@pytest.mark.parametrize(
    ("ref", "tags", "digest", "message"),
    [
        ("1.5.0", None, None, "tag fetch failed"),
        (f"1.5.0@sha256:{'a' * 64}", ["1.4.0", "1.5.0"], None, "digest query failed"),
    ],
)
def test_apply_container_raises_on_registry_failure_leaving_file_untouched(
    tmp_path, make_workspace, ref, tags, digest, message
) -> None:
    dockerfile = _dockerfile(tmp_path, ref=ref)
    before = dockerfile.read_bytes()
    ws = make_workspace(tmp_path, ecosystem="container", manager="container", label="repo")
    _write_global_hold(tmp_path)

    with (
        patch.object(container, "_fetch_tags", return_value=tags),
        patch.object(container, "_fetch_manifest_digest", return_value=digest),
        pytest.raises(RuntimeError, match=message),
    ):
        container.apply_container(ws)

    assert dockerfile.read_bytes() == before


def test_apply_container_ignores_expired_hold_without_rewriting_config(
    tmp_path,
    make_workspace,
) -> None:
    dockerfile = _dockerfile(tmp_path, ref="1.5.0")
    hold_config = tmp_path / ".repo-ops.toml"
    hold_config.write_text(
        '[[hold]]\npackage = "docker.io/library/node"\nmax_version = "1.0"\n'
        'until = "2020-01-01"\necosystem = "container"\n',
        encoding="utf-8",
    )
    original_hold_config = hold_config.read_bytes()
    ws = make_workspace(tmp_path, ecosystem="container", manager="container", label="repo")

    with patch.object(
        container,
        "_fetch_tags",
        return_value=["1.4.0", "1.5.0"],
    ):
        container.apply_container(ws)

    assert dockerfile.read_text(encoding="utf-8") == ("FROM docker.io/library/node:1.5.0\n")
    assert hold_config.read_bytes() == original_hold_config


def test_check_container_advances_a_held_tag_to_its_ceiling(tmp_path, make_workspace) -> None:
    _dockerfile(tmp_path, ref="1.0.0")
    ws = make_workspace(tmp_path, ecosystem="container", manager="container", label="repo")
    _write_global_hold(tmp_path)

    with patch.object(
        container, "_fetch_tags", return_value=["1.0.0", "1.4.2", "1.5.0-rc1", "2.0.0"]
    ):
        changes = container.check_container(ws)

    assert [(c.from_ver, c.to) for c in changes] == [("1.0.0", "1.4.2")]


def test_check_container_reports_a_held_row_when_already_at_the_ceiling(
    tmp_path, make_workspace
) -> None:
    _dockerfile(tmp_path, ref="1.4.2")
    ws = make_workspace(tmp_path, ecosystem="container", manager="container", label="repo")
    _write_global_hold(tmp_path)

    with patch.object(container, "_fetch_tags", return_value=["1.4.2", "2.0.0"]):
        changes = container.check_container(ws)

    assert len(changes) == 1 and "held at <=1.4" in changes[0].to


@pytest.mark.parametrize(
    "ref,tags,match",
    [
        ("1.5.0", None, "tag fetch failed"),
        (f"1.5.0@sha256:{'a' * 64}", ["1.4.0", "1.5.0"], "digest query failed for held tag"),
    ],
)
def test_apply_container_raises_when_hold_lookup_fails(
    tmp_path, make_workspace, ref, tags, match
) -> None:
    dockerfile = _dockerfile(tmp_path, ref=ref)
    before = dockerfile.read_bytes()
    ws = make_workspace(tmp_path, ecosystem="container", manager="container", label="repo")
    _write_global_hold(tmp_path)

    with (
        patch.object(container, "_fetch_tags", return_value=tags),
        patch.object(container, "_fetch_manifest_digest", return_value=None),
        pytest.raises(RuntimeError, match=match),
    ):
        container.apply_container(ws)
    assert dockerfile.read_bytes() == before


def test_hold_tag_target_keeps_a_rolling_pin_precision() -> None:
    from repo_ops_core.holds import HoldRule

    rule = HoldRule(package="node", max_version="22")
    tags = ["20", "22", "22.3.0", "24", "24.1.0"]
    assert container._resolve_hold_tag_target("24", tags, rule) == "22"


def test_target_within_hold_uses_core_hold_predicate(
    monkeypatch, make_workspace, tmp_path
) -> None:
    from repo_ops_core import holds
    from repo_ops_core.holds import HoldRule

    ws = make_workspace(tmp_path, ecosystem="container", manager="container", label="repo")
    rule = HoldRule(package="node", max_version="1.4")
    monkeypatch.setattr(container, "_resolve_container_hold", lambda *_: rule)
    calls = []

    def core_target_within_hold(target, active_rule):
        calls.append((target, active_rule))
        return False

    monkeypatch.setattr(holds, "target_within_hold", core_target_within_hold)

    assert not container._target_within_hold(ws, "node", "1.5.0")
    assert calls == [("1.5.0", rule)]
