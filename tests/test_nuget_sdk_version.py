"""``global.json`` ``sdk.version`` follows its feature band, per Microsoft's release index."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from repo_ops_core.holds import clear_hold_caches
from repo_ops_nuget import nuget

INDEX = {
    "releases-index": [
        {"channel-version": "10.0", "releases.json": "https://dotnet.test/10.0/releases.json"},
        {"channel-version": "9.0", "releases.json": "https://dotnet.test/9.0/releases.json"},
    ]
}
RELEASES = {
    "https://dotnet.test/10.0/releases.json": {
        "releases": [
            {"sdk": {"version": "10.0.100"}},
            {"sdk": {"version": "10.0.104"}},
            {"sdk": {"version": "10.0.200"}},
            {"sdk": {"version": "10.0.203"}},
            {"sdk": {"version": "11.0.100"}},
        ]
    },
    "https://dotnet.test/9.0/releases.json": {
        "releases": [
            {
                "sdk": {"version": "9.0.300"},
                "sdks": [{"version": "9.0.124"}, {"version": "9.0.300"}],
            }
        ]
    },
}


_REAL_INSTALLED_SDKS = nuget.installed_sdks.__wrapped__


@pytest.fixture(autouse=True)
def _index(monkeypatch: pytest.MonkeyPatch) -> None:
    documents = {nuget._SDK_INDEX: INDEX, **RELEASES}
    monkeypatch.setattr(nuget, "_get_json", documents.__getitem__)
    nuget.sdk_versions.cache_clear()
    monkeypatch.setattr(nuget, "installed_sdks", lambda: ())
    clear_hold_caches()


def _project(path: Path) -> None:
    (path / "App.csproj").write_text(
        "<Project><ItemGroup>"
        '<PackageReference Include="ThunderPipe.Sdk" Version="1.0.4" /></ItemGroup></Project>'
    )


def test_sdk_version_moves_to_the_newest_patch_in_its_band(tmp_path: Path, make_workspace) -> None:
    global_json = tmp_path / "global.json"
    global_json.write_text(json.dumps({"sdk": {"version": "10.0.100"}}, indent=2) + "\n")
    _project(tmp_path)

    with (
        patch.object(nuget, "_feed_versions", return_value=("1.0.4",)),
        patch.object(nuget, "_restore", return_value=None),
    ):
        changes, held = nuget.check_nuget(
            make_workspace(tmp_path, ecosystem="dotnet", manager="nuget", label="x")
        )
        nuget.apply_nuget(make_workspace(tmp_path, ecosystem="dotnet", manager="nuget", label="x"))

    assert [(c.name, c.from_ver, c.to) for c in changes] == [
        (nuget.SDK_NAME, "10.0.100", "10.0.104")
    ]
    assert held == []
    # The 10.0.200 band and the 11.0 major are both a different band.
    assert json.loads(global_json.read_text())["sdk"]["version"] == "10.0.104"


def test_each_global_json_rewrites_a_shared_sdk_target_once_in_the_report(
    tmp_path: Path, make_workspace
) -> None:
    global_jsons = [tmp_path / "global.json", tmp_path / "src" / "global.json"]
    global_jsons[1].parent.mkdir()
    for path in global_jsons:
        path.write_text(json.dumps({"sdk": {"version": "10.0.100"}}) + "\n")
    _project(tmp_path)
    ws = make_workspace(tmp_path, ecosystem="dotnet", manager="nuget", label="x")

    with patch.object(nuget, "_feed_versions", return_value=("1.0.4",)):
        changes, held = nuget.check_nuget(ws)
        nuget.apply_nuget(ws)

    assert [(change.name, change.from_ver, change.to) for change in changes] == [
        (nuget.SDK_NAME, "10.0.100", "10.0.104")
    ]
    assert held == []
    assert [json.loads(path.read_text())["sdk"]["version"] for path in global_jsons] == [
        "10.0.104",
        "10.0.104",
    ]


def test_roll_forward_disable_leaves_the_pin_at_its_own_policy(
    tmp_path: Path, make_workspace
) -> None:
    global_json = tmp_path / "global.json"
    global_json.write_text(
        json.dumps({"sdk": {"version": "10.0.100", "rollForward": "disable"}}, indent=2) + "\n"
    )
    _project(tmp_path)

    with patch.object(nuget, "_feed_versions", return_value=("1.0.4",)):
        changes, _held = nuget.check_nuget(
            make_workspace(tmp_path, ecosystem="dotnet", manager="nuget", label="x")
        )

    assert changes == []
    assert '"10.0.100"' in global_json.read_text()


def test_a_hold_named_dotnet_caps_the_sdk(tmp_path: Path, make_workspace) -> None:
    (tmp_path / ".repo-ops.toml").write_text(
        '[[hold]]\npackage = "dotnet"\nmax_version = "10.0.100"\n'
    )
    global_json = tmp_path / "global.json"
    global_json.write_text(json.dumps({"sdk": {"version": "10.0.100"}}, indent=2) + "\n")
    _project(tmp_path)

    with (
        patch.object(nuget, "_feed_versions", return_value=("1.0.4",)),
        patch.object(nuget, "_restore", return_value=None),
    ):
        changes, held = nuget.check_nuget(
            make_workspace(tmp_path, ecosystem="dotnet", manager="nuget", label="x")
        )
        nuget.apply_nuget(make_workspace(tmp_path, ecosystem="dotnet", manager="nuget", label="x"))

    assert changes == []
    assert [(h.name, h.to) for h in held] == [(nuget.SDK_NAME, "10.0.104")]
    assert '"10.0.100"' in global_json.read_text()


def test_sdk_version_sees_older_band_patches_listed_only_in_sdks(
    tmp_path: Path, make_workspace
) -> None:
    (tmp_path / "global.json").write_text(json.dumps({"sdk": {"version": "9.0.102"}}) + "\n")
    _project(tmp_path)

    with patch.object(nuget, "_feed_versions", return_value=("1.0.4",)):
        changes, _ = nuget.check_nuget(
            make_workspace(tmp_path, ecosystem="dotnet", manager="nuget", label="x")
        )

    assert [(c.name, c.to) for c in changes] == [(nuget.SDK_NAME, "9.0.124")]


@pytest.mark.parametrize(
    ("installed", "to", "held_to"),
    [
        # The machine's newest patch above the pin is as far as a verified bump can go.
        (("10.0.102", "10.0.203"), "10.0.102", None),
        # Nothing installed above the pin: no candidate, no hold row.
        (("10.0.100",), None, None),
    ],
)
def test_sdk_bump_stops_at_the_newest_installed_patch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    installed: tuple[str, ...],
    to: str | None,
    held_to: str | None,
    make_workspace,
) -> None:
    monkeypatch.setattr(nuget, "installed_sdks", lambda: installed)
    global_json = tmp_path / "global.json"
    global_json.write_text(json.dumps({"sdk": {"version": "10.0.100"}}, indent=2) + "\n")
    _project(tmp_path)

    with (
        patch.object(nuget, "_feed_versions", return_value=("1.0.4",)),
        patch.object(nuget, "_restore", return_value=None),
    ):
        changes, held = nuget.check_nuget(
            make_workspace(tmp_path, ecosystem="dotnet", manager="nuget", label="x")
        )
        nuget.apply_nuget(make_workspace(tmp_path, ecosystem="dotnet", manager="nuget", label="x"))

    assert [c.to for c in changes] == ([to] if to else [])
    assert [h.to for h in held] == ([held_to] if held_to else [])
    assert json.loads(global_json.read_text())["sdk"]["version"] == (to or "10.0.100")


def test_sdk_pin_ignores_missing_and_invalid_json(tmp_path: Path) -> None:
    bad = tmp_path / "global.json"
    bad.write_text("{not json")
    assert nuget.sdk_pin(tmp_path / "absent.json") is None
    assert nuget.sdk_pin(bad) is None


def test_sdk_versions_empty_when_the_index_is_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    def offline(url: str) -> object:
        raise OSError("offline")

    monkeypatch.setattr(nuget, "_get_json", offline)
    assert nuget.sdk_versions() == ()


def test_sdk_versions_retries_incomplete_results(monkeypatch: pytest.MonkeyPatch) -> None:
    documents = {nuget._SDK_INDEX: INDEX, **RELEASES}
    failing = {nuget._SDK_INDEX, "https://dotnet.test/10.0/releases.json"}

    def flaky(url: str) -> object:
        if url in failing:
            failing.remove(url)
            raise OSError("temporarily unavailable")
        return documents[url]

    monkeypatch.setattr(nuget, "_get_json", flaky)
    assert nuget.sdk_versions() == ()
    assert nuget.sdk_versions() == ("9.0.300", "9.0.124")
    assert nuget.sdk_versions() == (
        "10.0.100",
        "10.0.104",
        "10.0.200",
        "10.0.203",
        "11.0.100",
        "9.0.300",
        "9.0.124",
    )


def test_sdk_versions_keep_the_channels_that_load(monkeypatch: pytest.MonkeyPatch) -> None:
    documents = {nuget._SDK_INDEX: INDEX, **RELEASES}

    def flaky(url: str) -> object:
        if "10.0" in url and url != nuget._SDK_INDEX:
            raise OSError("down")
        return documents[url]

    monkeypatch.setattr(nuget, "_get_json", flaky)
    assert nuget.sdk_versions() == ("9.0.300", "9.0.124")


def test_sdk_versions_fetch_only_the_requested_channel(monkeypatch: pytest.MonkeyPatch) -> None:
    documents = {nuget._SDK_INDEX: INDEX, **RELEASES}
    fetched: list[str] = []

    def spy(url: str) -> object:
        fetched.append(url)
        return documents[url]

    monkeypatch.setattr(nuget, "_get_json", spy)
    assert nuget.sdk_versions("9.0") == ("9.0.300", "9.0.124")
    assert fetched == [nuget._SDK_INDEX, "https://dotnet.test/9.0/releases.json"]


def test_sdk_versions_reuses_index_across_channels(monkeypatch: pytest.MonkeyPatch) -> None:
    documents = {nuget._SDK_INDEX: INDEX, **RELEASES}
    fetched: list[str] = []

    def spy(url: str) -> object:
        fetched.append(url)
        return documents[url]

    monkeypatch.setattr(nuget, "_get_json", spy)
    assert nuget.sdk_versions("9.0") == ("9.0.300", "9.0.124")
    assert nuget.sdk_versions("10.0") == (
        "10.0.100",
        "10.0.104",
        "10.0.200",
        "10.0.203",
        "11.0.100",
    )
    assert fetched.count(nuget._SDK_INDEX) == 1


@pytest.mark.parametrize(
    ("returncode", "stdout", "expected"),
    [
        (
            0,
            "9.0.300 [/usr/share/dotnet/sdk]\n10.0.104 [/x]\nnot a version\n",
            ("9.0.300", "10.0.104"),
        ),
        (1, "9.0.300 [/x]\n", ()),
    ],
)
def test_installed_sdks_parses_dotnet_list(
    returncode: int, stdout: str, expected, make_proc
) -> None:
    proc = make_proc(returncode=returncode, stdout=stdout)
    with patch.object(nuget, "run", return_value=proc):
        assert _REAL_INSTALLED_SDKS() == expected
