"""Tests for container v2 registry features.

Covers:
- OCI bearer-challenge flow (401 → token → retry) for generic registries
- docker.io direct token fetch (no probe RTT)
- Basic-auth from ~/.docker/config.json (DOCKER_CONFIG env honoured)
- credsStore-only config → report-only
- Digest refresh plan+apply byte-preservation
- Compose build.dockerfile resolution matrix (string form, mapping form, context+dockerfile)

No real network calls are made; urllib is monkeypatched throughout.
"""

from __future__ import annotations

import base64
import json
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch
from urllib.parse import urlsplit

import pytest
from _http_doubles import make_http_error, make_http_response

from repo_ops_container import container as container_module
from repo_ops_container.container import (
    _basic_auth_for_host,
    _compose_build_dockerfiles,
    _fetch_tags,
    _fetch_token_for_registry,
    _parse_www_authenticate,
    _realm_host_trusted,
    _resolve_manifest_digest,
    apply_container,
    check_container,
    find_container_files,
    is_container_workspace,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def clear_registry_caches() -> None:
    container_module._tag_lists.clear()
    container_module._registry_tokens.clear()
    container_module._manifest_digests.clear()
    container_module._registry_locks.clear()


# ---------------------------------------------------------------------------
# _parse_www_authenticate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "header, expected",
    [
        (
            'Bearer realm="https://auth.example.com/token",service="registry.example.com",scope="repository:myimage:pull"',
            {
                "realm": "https://auth.example.com/token",
                "service": "registry.example.com",
                "scope": "repository:myimage:pull",
            },
        ),
        (
            "Bearer realm=https://auth.example.com/token,service=registry.example.com",
            {
                "realm": "https://auth.example.com/token",
                "service": "registry.example.com",
            },
        ),
    ],
)
def test_parse_www_authenticate(header: str, expected: dict[str, str]) -> None:
    result = _parse_www_authenticate(header)
    for key, value in expected.items():
        assert result[key] == value


def test_parse_www_authenticate_no_scope() -> None:
    header = 'Bearer realm="https://auth.example.com/token",service="registry.example.com"'
    result = _parse_www_authenticate(header)
    assert "scope" not in result


# ---------------------------------------------------------------------------
# _load_docker_config / _basic_auth_for_host
# ---------------------------------------------------------------------------


_creds = base64.b64encode(b"user:pass").decode()
_hub_creds = base64.b64encode(b"dockerhub_user:token").decode()


@pytest.mark.parametrize(
    "cfg, host, expected",
    [
        ({"auths": {"ghcr.io": {"auth": _creds}}}, "ghcr.io", f"Basic {_creds}"),
        ({"auths": {"ghcr.io": {"auth": "dXNlcjpwYXNz"}}}, "quay.io", None),
        (None, "ghcr.io", None),
        # Only a credsStore entry → no auth key → None (report-only path).
        ({"auths": {}, "credsStore": "osxkeychain"}, "ghcr.io", None),
        # docker.io auth stored under index.docker.io/v1/ is found for registry-1.
        (
            {"auths": {"https://index.docker.io/v1/": {"auth": _hub_creds}}},
            "registry-1.docker.io",
            f"Basic {_hub_creds}",
        ),
    ],
)
def test_basic_auth_for_host(
    cfg: dict | None, host: str, expected: str | None, tmp_path: Path
) -> None:
    if cfg is not None:
        (tmp_path / "config.json").write_text(json.dumps(cfg))

    with patch.dict("os.environ", {"DOCKER_CONFIG": str(tmp_path)}):
        result = _basic_auth_for_host(host)

    assert result == expected


# ---------------------------------------------------------------------------
# _fetch_token_for_registry — challenge flow
# ---------------------------------------------------------------------------


def test_fetch_token_docker_io_direct() -> None:
    """docker.io uses the known endpoint, no probe RTT."""
    token_resp = make_http_response(json.dumps({"token": "mytoken123"}).encode())

    with patch("urllib.request.OpenerDirector.open", return_value=token_resp) as mock_open:
        result = _fetch_token_for_registry("registry-1.docker.io", "library/nginx", None)

    assert result == "mytoken123"
    # Should have called the Docker auth endpoint directly
    url_called = mock_open.call_args[0][0].full_url
    assert urlsplit(url_called).hostname == "auth.docker.io"


def test_fetch_token_generic_registry_challenge_flow() -> None:
    """Generic registry: probe /v2/ → 401 → parse challenge → fetch token."""
    probe_error = make_http_error(
        401,
        headers={
            "WWW-Authenticate": 'Bearer realm="https://quay.io/v2/auth",service="quay.io",scope="repository:org/img:pull"'
        },
    )
    token_resp = make_http_response(json.dumps({"token": "quay_token"}).encode())

    call_count = 0

    def side_effect(req: Any, timeout: int = 10) -> Any:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise probe_error
        return token_resp

    with patch("urllib.request.OpenerDirector.open", side_effect=side_effect):
        result = _fetch_token_for_registry("quay.io", "org/img", None)

    assert result == "quay_token"
    assert call_count == 2  # probe + token fetch


def test_fetch_token_ignores_placeholder_scope_in_challenge() -> None:
    """Scope must come from the repo queried, not the /v2/ challenge.

    The probe is against /v2/, which is not repo-specific, so a registry can
    only advertise a placeholder. ghcr.io returns a literal
    `repository:user/image:pull`; a token minted for that grants no access to
    the real repo, so every ghcr.io digest refresh failed closed.
    """
    probe_error = make_http_error(
        401,
        headers={
            "WWW-Authenticate": (
                'Bearer realm="https://ghcr.io/token",service="ghcr.io",'
                'scope="repository:user/image:pull"'
            )
        },
    )
    token_resp = make_http_response(json.dumps({"token": "ghcr_token"}).encode())
    requested_urls: list[str] = []

    def side_effect(req: Any, timeout: int = 10) -> Any:
        requested_urls.append(req.full_url)
        if len(requested_urls) == 1:
            raise probe_error
        return token_resp

    with patch("urllib.request.OpenerDirector.open", side_effect=side_effect):
        result = _fetch_token_for_registry("ghcr.io", "ggml-org/llama.cpp", None)

    assert result == "ghcr_token"
    token_url = requested_urls[1]
    assert "repository%3Aggml-org%2Fllama.cpp%3Apull" in token_url or (
        "repository:ggml-org/llama.cpp:pull" in token_url
    )
    assert "user%2Fimage" not in token_url
    assert "user/image" not in token_url


def test_fetch_token_generic_registry_200_probe_returns_none() -> None:
    """If /v2/ returns 200 (no auth needed), token is None."""
    probe_resp = make_http_response(b"{}")

    with patch("urllib.request.OpenerDirector.open", return_value=probe_resp):
        result = _fetch_token_for_registry("internal.registry.local", "app/img", None)

    assert result is None


def test_fetch_token_rejects_http_and_off_host_realm() -> None:
    """A 401 realm must be https on the registry host; Basic never leaves that host."""
    creds = base64.b64encode(b"user:pass").decode()
    basic_auth = f"Basic {creds}"
    seen: list[urllib.request.Request] = []

    def side_effect(req: Any, timeout: int = 10) -> Any:
        seen.append(req)
        raise make_http_error(
            401,
            headers={
                "WWW-Authenticate": (
                    'Bearer realm="http://169.254.169.254/latest/meta-data",service="evil.example"'
                )
            },
        )

    with patch("urllib.request.OpenerDirector.open", side_effect=side_effect):
        assert _fetch_token_for_registry("evil.example", "img", basic_auth) is None

    assert all("169.254.169.254" not in req.full_url for req in seen)
    assert all(req.get_header("Authorization") is None for req in seen)

    seen.clear()

    def off_host(req: Any, timeout: int = 10) -> Any:
        seen.append(req)
        raise make_http_error(
            401,
            headers={
                "WWW-Authenticate": (
                    'Bearer realm="https://exfil.example/token",service="evil.example"'
                )
            },
        )

    with patch("urllib.request.OpenerDirector.open", side_effect=off_host):
        assert _fetch_token_for_registry("evil.example", "img", basic_auth) is None

    assert all("exfil.example" not in req.full_url for req in seen)
    assert all(req.get_header("Authorization") is None for req in seen)


def test_fetch_token_with_basic_auth_forwarded() -> None:
    """Basic-auth is forwarded to the token endpoint."""
    creds = base64.b64encode(b"user:pass").decode()
    basic_auth = f"Basic {creds}"

    token_resp = make_http_response(json.dumps({"token": "authed_token"}).encode())

    with patch("urllib.request.OpenerDirector.open", return_value=token_resp) as mock_open:
        result = _fetch_token_for_registry("registry-1.docker.io", "library/nginx", basic_auth)

    assert result == "authed_token"
    # Verify Authorization header was passed
    req = mock_open.call_args[0][0]
    assert req.get_header("Authorization") == basic_auth


# ---------------------------------------------------------------------------
# _fetch_tags — generic challenge flow integration
# ---------------------------------------------------------------------------


def test_fetch_tags_challenge_flow_quay(tmp_path: Path) -> None:
    """_fetch_tags for quay.io: probe→401→token→tags/list success."""
    probe_error = make_http_error(
        401,
        headers={"WWW-Authenticate": 'Bearer realm="https://quay.io/v2/auth",service="quay.io"'},
    )
    token_resp = make_http_response(json.dumps({"token": "quay_token"}).encode())
    tags_resp = make_http_response(
        json.dumps({"name": "org/myapp", "tags": ["1.0", "1.1", "1.2"]}).encode()
    )

    call_n = 0

    def side_effect(req: Any, timeout: int = 10) -> Any:
        nonlocal call_n
        call_n += 1
        if call_n == 1:
            raise probe_error  # /v2/ probe
        if call_n == 2:
            return token_resp  # token fetch
        return tags_resp  # tags/list

    with patch("urllib.request.OpenerDirector.open", side_effect=side_effect):
        tags = _fetch_tags("quay.io/org/myapp")

    assert tags == ["1.0", "1.1", "1.2"]


def test_registry_results_are_shared_by_identical_pins(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = {"tags": 0, "token": 0, "manifest": 0}

    def download_tags(image: str) -> list[str]:
        calls["tags"] += 1
        return ["1.0", "1.1"]

    def download_token(host: str, repo: str, basic_auth: str | None) -> str:
        calls["token"] += 1
        return "cached-token"

    def download_manifest(image: str, tag: str) -> tuple[str, None]:
        calls["manifest"] += 1
        return "sha256:abc", None

    monkeypatch.setattr(container_module, "_download_tags", download_tags)
    monkeypatch.setattr(container_module, "_download_token_for_registry", download_token)
    monkeypatch.setattr(container_module, "_download_manifest_digest", download_manifest)

    assert _fetch_tags("ghcr.io/org/shared") == ["1.0", "1.1"]
    assert _fetch_tags("ghcr.io/org/shared") == ["1.0", "1.1"]
    assert container_module._fetch_token_for_registry("ghcr.io", "org/shared", None) == (
        "cached-token"
    )
    assert container_module._fetch_token_for_registry("ghcr.io", "org/shared", None) == (
        "cached-token"
    )
    assert _resolve_manifest_digest("ghcr.io/org/shared", "1.1") == ("sha256:abc", None)
    assert _resolve_manifest_digest("ghcr.io/org/shared", "1.1") == ("sha256:abc", None)
    assert calls == {"tags": 1, "token": 1, "manifest": 1}


def test_a_registry_token_is_renewed_before_it_can_expire(monkeypatch: pytest.MonkeyPatch) -> None:
    now = 1000.0
    minted = iter(["first", "second"])
    monkeypatch.setattr(container_module.time, "monotonic", lambda: now)
    monkeypatch.setattr(
        container_module, "_download_token_for_registry", lambda *_args: next(minted)
    )

    def token() -> str | None:
        return container_module._fetch_token_for_registry("ghcr.io", "org/long", None)

    assert token() == "first"
    now += 44
    assert token() == "first"
    now += 16
    assert token() == "second"


def test_fetch_tags_retries_server_error_once(monkeypatch: pytest.MonkeyPatch) -> None:
    response = make_http_response(json.dumps({"tags": ["1.0", "1.1"]}).encode())
    requests = 0

    def open_once_then_succeed(*args: Any, **kwargs: Any) -> Any:
        nonlocal requests
        requests += 1
        if requests == 1:
            raise make_http_error(503)
        return response

    monkeypatch.setattr(container_module, "_resolve_auth_for_host", lambda _host: None)
    monkeypatch.setattr(container_module, "_fetch_token_for_registry", lambda *_args: None)
    monkeypatch.setattr(container_module, "open_url", open_once_then_succeed)
    monkeypatch.setattr(container_module, "_registry_backoff", lambda: None)

    assert _fetch_tags("ghcr.io/org/retry") == ["1.0", "1.1"]
    assert requests == 2


def test_registry_forbidden_is_reported_as_lookup_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_container_workspace: Any,
) -> None:
    (tmp_path / "Dockerfile").write_text("FROM ghcr.io/org/forbidden:1.0\n")
    monkeypatch.setattr(container_module, "_resolve_auth_for_host", lambda _host: None)
    monkeypatch.setattr(container_module, "_fetch_token_for_registry", lambda *_args: None)
    requests = 0

    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal requests
        requests += 1
        raise make_http_error(403)

    monkeypatch.setattr(container_module, "open_url", forbidden)

    changes = check_container(make_container_workspace(tmp_path))

    assert len(changes) == 1
    assert changes[0].to == "[report-only] registry query failed"
    assert requests == 1
    assert _fetch_tags("ghcr.io/org/forbidden") is None
    assert requests == 2


def test_fetch_tags_challenge_flow_gcr(tmp_path: Path) -> None:
    """_fetch_tags for gcr.io: probe→401→token→tags/list success."""
    probe_error = make_http_error(
        401,
        headers={
            "WWW-Authenticate": (
                'Bearer realm="https://gcr.io/v2/token",service="gcr.io",'
                'scope="repository:project/img:pull"'
            )
        },
    )
    token_resp = make_http_response(json.dumps({"token": "gcr_token"}).encode())
    tags_resp = make_http_response(
        json.dumps({"name": "project/img", "tags": ["1.0", "1.1"]}).encode()
    )

    call_n = 0

    def side_effect(req: Any, timeout: int = 10) -> Any:
        nonlocal call_n
        call_n += 1
        if call_n == 1:
            raise probe_error
        if call_n == 2:
            url = req.full_url if hasattr(req, "full_url") else str(req)
            assert urlsplit(url).hostname == "gcr.io"
            return token_resp
        return tags_resp

    with patch("urllib.request.OpenerDirector.open", side_effect=side_effect):
        tags = _fetch_tags("gcr.io/project/img")

    assert tags == ["1.0", "1.1"]


def test_fetch_token_mcr_challenge_flow() -> None:
    """mcr.microsoft.com: probe→401→parse challenge→fetch token."""
    probe_error = make_http_error(
        401,
        headers={
            "WWW-Authenticate": (
                'Bearer realm="https://mcr.microsoft.com/v2/auth",'
                'service="mcr.microsoft.com",'
                'scope="repository:dotnet/runtime:pull"'
            )
        },
    )
    token_resp = make_http_response(json.dumps({"token": "mcr_token"}).encode())

    call_count = 0

    def side_effect(req: Any, timeout: int = 10) -> Any:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise probe_error
        return token_resp

    with patch("urllib.request.OpenerDirector.open", side_effect=side_effect):
        result = _fetch_token_for_registry("mcr.microsoft.com", "dotnet/runtime", None)

    assert result == "mcr_token"
    assert call_count == 2


def test_fetch_tags_challenge_flow_mcr(tmp_path: Path) -> None:
    """_fetch_tags for mcr.microsoft.com uses the generic bearer challenge path."""
    probe_error = make_http_error(
        401,
        headers={
            "WWW-Authenticate": (
                'Bearer realm="https://mcr.microsoft.com/v2/auth",service="mcr.microsoft.com"'
            )
        },
    )
    token_resp = make_http_response(json.dumps({"token": "mcr_token"}).encode())
    tags_resp = make_http_response(
        json.dumps({"name": "dotnet/runtime", "tags": ["8.0", "8.0.1"]}).encode()
    )

    call_n = 0

    def side_effect(req: Any, timeout: int = 10) -> Any:
        nonlocal call_n
        call_n += 1
        if call_n == 1:
            raise probe_error
        if call_n == 2:
            return token_resp
        return tags_resp

    with patch("urllib.request.OpenerDirector.open", side_effect=side_effect):
        tags = _fetch_tags("mcr.microsoft.com/dotnet/runtime")

    assert tags == ["8.0", "8.0.1"]


def test_fetch_tags_with_basic_auth(tmp_path: Path) -> None:
    """_fetch_tags uses Basic auth from docker config."""
    creds = base64.b64encode(b"user:pass").decode()
    cfg = {"auths": {"ghcr.io": {"auth": creds}}}
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(json.dumps(cfg))

    token_resp = make_http_response(json.dumps({"token": "ghcr_token"}).encode())
    tags_resp = make_http_response(json.dumps({"tags": ["2.0", "2.1"]}).encode())

    call_n = 0

    def side_effect(req: Any, timeout: int = 10) -> Any:
        nonlocal call_n
        call_n += 1
        if call_n == 1:
            raise make_http_error(
                401,
                headers={
                    "WWW-Authenticate": 'Bearer realm="https://ghcr.io/token",service="ghcr.io"'
                },
            )
        if call_n == 2:
            # Verify basic auth is forwarded
            assert req.get_header("Authorization") == f"Basic {creds}"
            return token_resp
        return tags_resp

    with (
        patch("urllib.request.OpenerDirector.open", side_effect=side_effect),
        patch.dict("os.environ", {"DOCKER_CONFIG": str(tmp_path)}),
    ):
        tags = _fetch_tags("ghcr.io/org/img")

    assert tags == ["2.0", "2.1"]


def test_fetch_tags_creds_store_only_still_works_anonymously(tmp_path: Path) -> None:
    """credsStore-only config: no auth key → anonymous token fetch still attempted."""
    cfg = {"auths": {}, "credsStore": "osxkeychain"}
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(json.dumps(cfg))

    # ghcr.io: probe → 401 → token fetch (anonymous) → tags
    probe_error = make_http_error(
        401,
        headers={"WWW-Authenticate": 'Bearer realm="https://ghcr.io/token",service="ghcr.io"'},
    )
    token_resp = make_http_response(json.dumps({"token": "anon_token"}).encode())
    tags_resp = make_http_response(json.dumps({"tags": ["1.0"]}).encode())

    call_n = 0

    def side_effect(req: Any, timeout: int = 10) -> Any:
        nonlocal call_n
        call_n += 1
        if call_n == 1:
            raise probe_error
        if call_n == 2:
            # No Authorization header (anonymous)
            assert req.get_header("Authorization") is None
            return token_resp
        return tags_resp

    with (
        patch("urllib.request.OpenerDirector.open", side_effect=side_effect),
        patch.dict("os.environ", {"DOCKER_CONFIG": str(tmp_path)}),
    ):
        tags = _fetch_tags("ghcr.io/org/img")

    assert tags == ["1.0"]


def test_fetch_tags_creds_store_check_reports_report_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make_container_workspace: Any
) -> None:
    """check_container with a credsStore-only config: result is still reported
    (anonymous fetch proceeds; no special creds-helper-only error path needed
    since we fall back to anonymous gracefully)."""
    cfg = {"auths": {}, "credsStore": "osxkeychain"}
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(json.dumps(cfg))

    (tmp_path / "Dockerfile").write_text("FROM ghcr.io/org/img:1.0\n")

    with (
        patch(
            "repo_ops_container.container._fetch_tags",
            return_value=["1.0", "1.1"],
        ),
        patch.dict("os.environ", {"DOCKER_CONFIG": str(tmp_path)}),
    ):
        changes = check_container(make_container_workspace(tmp_path))

    assert len(changes) == 1
    assert changes[0].to == "1.1"


# ---------------------------------------------------------------------------
# Digest refresh — check (plan)
# ---------------------------------------------------------------------------

_OLD_DIGEST = "sha256:aaaa1111bbbb2222cccc3333dddd4444eeee5555ffff6666aaaa1111bbbb2222"
_NEW_DIGEST = "sha256:1111aaaa2222bbbb3333cccc4444dddd5555eeee6666ffff1111aaaa2222bbbb"


def test_digest_refresh_check_reports_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make_container_workspace: Any
) -> None:
    """A changed digest for the same tag → actionable Change."""
    (tmp_path / "Dockerfile").write_text(f"FROM nginx:1.25@{_OLD_DIGEST}\n")

    with (
        patch(
            "repo_ops_container.container._fetch_tags",
            return_value=["1.25"],
        ),
        patch(
            "repo_ops_container.container._fetch_manifest_digest",
            return_value=_NEW_DIGEST,
        ),
    ):
        changes = check_container(make_container_workspace(tmp_path))

    assert len(changes) == 1
    c = changes[0]
    assert "[report-only]" not in c.to
    assert c.from_ver == _OLD_DIGEST
    assert c.to == _NEW_DIGEST


def test_digest_pinned_tag_advances_with_its_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make_container_workspace: Any
) -> None:
    """A tag+digest pin advances the tag, carrying the new tag's digest."""
    (tmp_path / "Dockerfile").write_text(f"FROM nginx:1.25@{_OLD_DIGEST}\n")

    with (
        patch(
            "repo_ops_container.container._fetch_tags",
            return_value=["1.25", "1.27"],
        ),
        patch(
            "repo_ops_container.container._fetch_manifest_digest",
            return_value=_NEW_DIGEST,
        ),
    ):
        changes = check_container(make_container_workspace(tmp_path))

    assert len(changes) == 1
    c = changes[0]
    assert "[report-only]" not in c.to
    assert c.from_ver == f"1.25@{_OLD_DIGEST}"
    assert c.to == f"1.27@{_NEW_DIGEST}"


def test_digest_pinned_tag_advance_applies_both_halves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make_container_workspace: Any
) -> None:
    """Applying a tag advance rewrites tag and digest together, never just one."""
    df = tmp_path / "Dockerfile"
    df.write_text(f"FROM nginx:1.25@{_OLD_DIGEST} AS build\nRUN true\n")

    with (
        patch(
            "repo_ops_container.container._fetch_tags",
            return_value=["1.25", "1.27"],
        ),
        patch(
            "repo_ops_container.container._fetch_manifest_digest",
            return_value=_NEW_DIGEST,
        ),
    ):
        apply_container(make_container_workspace(tmp_path))

    assert df.read_text() == f"FROM nginx:1.27@{_NEW_DIGEST} AS build\nRUN true\n"


def test_digest_refresh_check_already_current(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make_container_workspace: Any
) -> None:
    """Digest is already current → no Change emitted."""
    (tmp_path / "Dockerfile").write_text(f"FROM nginx:1.25@{_OLD_DIGEST}\n")

    with (
        patch(
            "repo_ops_container.container._fetch_tags",
            return_value=["1.25"],
        ),
        patch(
            "repo_ops_container.container._fetch_manifest_digest",
            return_value=_OLD_DIGEST,
        ),
    ):
        changes = check_container(make_container_workspace(tmp_path))

    assert changes == []


def test_digest_refresh_check_query_failure_report_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make_container_workspace: Any
) -> None:
    """Digest query failure → report-only."""
    (tmp_path / "Dockerfile").write_text(f"FROM nginx:1.25@{_OLD_DIGEST}\n")

    with (
        patch("repo_ops_container.container._fetch_tags", return_value=["1.25"]),
        patch(
            "repo_ops_container.container._fetch_manifest_digest",
            return_value=None,
        ),
    ):
        changes = check_container(make_container_workspace(tmp_path))

    assert len(changes) == 1
    assert changes[0].to == "[report-only] digest query failed"


# ---------------------------------------------------------------------------
# Digest refresh — apply (byte-preservation)
# ---------------------------------------------------------------------------


def test_digest_refresh_apply_byte_preserving(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make_container_workspace: Any
) -> None:
    """apply_container rewrites only the digest, preserving all other bytes."""
    dockerfile = tmp_path / "Dockerfile"
    original = (
        f"# syntax=docker/dockerfile:1\n"
        f"FROM nginx:1.25@{_OLD_DIGEST}\n"
        f"RUN apt-get update\n"
        f"EXPOSE 80\n"
    )
    dockerfile.write_text(original, encoding="utf-8")

    with (
        patch(
            "repo_ops_container.container._fetch_tags",
            return_value=["1.25"],
        ),
        patch(
            "repo_ops_container.container._fetch_manifest_digest",
            return_value=_NEW_DIGEST,
        ),
    ):
        apply_container(make_container_workspace(tmp_path))

    result = dockerfile.read_text(encoding="utf-8")
    # Digest updated
    assert _NEW_DIGEST in result
    assert _OLD_DIGEST not in result
    # Tag preserved
    assert "nginx:1.25@" in result
    # Other lines untouched
    assert "# syntax=docker/dockerfile:1\n" in result
    assert "RUN apt-get update\n" in result
    assert "EXPOSE 80\n" in result


def test_digest_refresh_apply_crlf_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make_container_workspace: Any
) -> None:
    """CRLF line endings survive digest refresh apply."""
    dockerfile = tmp_path / "Dockerfile"
    original_bytes = f"FROM nginx:1.25@{_OLD_DIGEST}\r\nEXPOSE 80\r\n".encode()
    dockerfile.write_bytes(original_bytes)

    with (
        patch("repo_ops_container.container._fetch_tags", return_value=["1.25"]),
        patch(
            "repo_ops_container.container._fetch_manifest_digest",
            return_value=_NEW_DIGEST,
        ),
    ):
        apply_container(make_container_workspace(tmp_path))

    result = dockerfile.read_bytes()
    assert _NEW_DIGEST.encode() in result
    assert b"EXPOSE 80\r\n" in result


# ---------------------------------------------------------------------------
# Digest refresh — multi-stage: same image pinned at different digests
# ---------------------------------------------------------------------------


def test_digest_refresh_check_multi_stage_stale_occurrence_detected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make_container_workspace: Any
) -> None:
    """Two FROM lines pin the same image:tag; only one digest is stale.

    Each occurrence must be checked independently — the stage that already has
    the current digest must not shadow the drifted one.  The registry is still
    queried only once per (image, tag).
    """
    (tmp_path / "Dockerfile").write_text(
        f"FROM nginx:1.25@{_NEW_DIGEST} AS build\nFROM nginx:1.25@{_OLD_DIGEST} AS runtime\n"
    )

    with (
        patch(
            "repo_ops_container.container._fetch_tags",
            return_value=["1.25"],
        ),
        patch(
            "repo_ops_container.container._fetch_manifest_digest",
            return_value=_NEW_DIGEST,
        ) as mock_digest,
    ):
        changes = check_container(make_container_workspace(tmp_path))

    assert len(changes) == 1
    assert changes[0].from_ver == _OLD_DIGEST
    assert changes[0].to == _NEW_DIGEST
    assert mock_digest.call_count == 1


def test_digest_refresh_apply_multi_stage_stale_occurrence_fixed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make_container_workspace: Any
) -> None:
    """apply refreshes the stale stage while leaving the current one intact."""
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text(
        f"FROM nginx:1.25@{_NEW_DIGEST} AS build\n"
        f"COPY --from=build /venv /venv\n"
        f"FROM nginx:1.25@{_OLD_DIGEST} AS runtime\n"
    )

    with (
        patch("repo_ops_container.container._fetch_tags", return_value=["1.25"]),
        patch(
            "repo_ops_container.container._fetch_manifest_digest",
            return_value=_NEW_DIGEST,
        ),
    ):
        apply_container(make_container_workspace(tmp_path))

    result = dockerfile.read_text(encoding="utf-8")
    assert _OLD_DIGEST not in result
    assert result.count(_NEW_DIGEST) == 2
    assert "AS build\n" in result
    assert "AS runtime\n" in result
    assert "COPY --from=build /venv /venv\n" in result


def test_digest_refresh_apply_same_stale_digest_on_all_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make_container_workspace: Any
) -> None:
    """Every line carrying the stale digest is patched, not just the first."""
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text(
        f"FROM nginx:1.25@{_OLD_DIGEST} AS build\nFROM nginx:1.25@{_OLD_DIGEST} AS runtime\n"
    )

    with (
        patch("repo_ops_container.container._fetch_tags", return_value=["1.25"]),
        patch(
            "repo_ops_container.container._fetch_manifest_digest",
            return_value=_NEW_DIGEST,
        ),
    ):
        apply_container(make_container_workspace(tmp_path))

    result = dockerfile.read_text(encoding="utf-8")
    assert _OLD_DIGEST not in result
    assert result.count(_NEW_DIGEST) == 2


# ---------------------------------------------------------------------------
# Compose build.dockerfile resolution
# ---------------------------------------------------------------------------


def test_compose_build_string_form(tmp_path: Path) -> None:
    """Short string form: ``build: ./app`` → Dockerfile in app/."""
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    dockerfile = app_dir / "Dockerfile"
    dockerfile.write_text("FROM python:3.12\n")

    compose = tmp_path / "docker-compose.yml"
    compose.write_text("services:\n  app:\n    build: ./app\n")

    result = _compose_build_dockerfiles(compose)
    assert len(result) == 1
    assert result[0].resolve() == dockerfile.resolve()


def test_compose_build_mapping_with_dockerfile(tmp_path: Path) -> None:
    """Mapping form with explicit dockerfile key."""
    custom_df = tmp_path / "Dockerfile.prod"
    custom_df.write_text("FROM python:3.12\n")

    compose = tmp_path / "docker-compose.yml"
    compose.write_text(
        "services:\n  app:\n    build:\n      context: .\n      dockerfile: Dockerfile.prod\n"
    )

    result = _compose_build_dockerfiles(compose)
    assert len(result) == 1
    assert result[0].resolve() == custom_df.resolve()


def test_compose_build_mapping_context_only(tmp_path: Path) -> None:
    """Mapping form with only context → look for default Dockerfile."""
    sub_dir = tmp_path / "backend"
    sub_dir.mkdir()
    df = sub_dir / "Dockerfile"
    df.write_text("FROM golang:1.22\n")

    compose = tmp_path / "docker-compose.yml"
    compose.write_text("services:\n  api:\n    build:\n      context: ./backend\n")

    result = _compose_build_dockerfiles(compose)
    assert len(result) == 1
    assert result[0].resolve() == df.resolve()


def test_compose_build_nonexistent_dockerfile_excluded(tmp_path: Path) -> None:
    """If the referenced Dockerfile does not exist, it is not included."""
    compose = tmp_path / "docker-compose.yml"
    compose.write_text("services:\n  app:\n    build: ./missing_dir\n")

    result = _compose_build_dockerfiles(compose)
    assert result == []


def test_compose_build_parent_escape_is_ignored(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    victim = tmp_path / "victim" / "Dockerfile"
    victim.parent.mkdir()
    victim.write_text("FROM alpine:3.18\n", encoding="utf-8")
    (repo / "docker-compose.yml").write_text(
        "services:\n  app:\n    build: ../victim\n",
        encoding="utf-8",
    )

    files = find_container_files(repo)
    assert victim.resolve() not in {path.resolve() for path in files}
    assert _compose_build_dockerfiles(repo / "docker-compose.yml") == []


def test_compose_build_context_parent_inside_repo_is_kept(tmp_path: Path) -> None:
    """``context: ..`` from a compose file in a repo subdirectory stays in the repo."""
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "Dockerfile").write_text("FROM alpine:3.18\n", encoding="utf-8")
    deploy = repo / "deploy"
    deploy.mkdir()
    (deploy / "docker-compose.yml").write_text(
        "services:\n  app:\n    build:\n      context: ..\n",
        encoding="utf-8",
    )

    result = _compose_build_dockerfiles(deploy / "docker-compose.yml")
    assert result == [repo / "Dockerfile"]


def test_find_container_files_matches_compose_variants(tmp_path: Path) -> None:
    for name in ("compose.override.yaml", "docker-compose.prod.yml", "web.compose.yml"):
        (tmp_path / name).write_text("services: {}\n")
    (tmp_path / "compose.txt").write_text("")
    names = sorted(f.name for f in find_container_files(tmp_path))
    assert names == ["compose.override.yaml", "docker-compose.prod.yml", "web.compose.yml"]


def test_vanished_directory_has_no_container_files(tmp_path: Path) -> None:
    gone = tmp_path / "gone"
    assert find_container_files(gone) == []
    assert not is_container_workspace(gone)


def test_compose_build_dedup_in_find_container_files(tmp_path: Path) -> None:
    """A Dockerfile already discovered as a sibling is not duplicated."""
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("FROM nginx:1.25\n")

    compose = tmp_path / "docker-compose.yml"
    compose.write_text("services:\n  web:\n    build: .\n")

    files = find_container_files(tmp_path)
    paths = [f.resolve() for f in files]
    # Dockerfile should appear only once
    dockerfile_entries = [p for p in paths if p.name == "Dockerfile"]
    assert len(dockerfile_entries) == 1


def test_compose_build_dockerfile_included_in_check(
    tmp_path: Path,
    make_container_workspace: Any,
) -> None:
    """check_container discovers images from a Dockerfile referenced via compose build:."""
    sub_dir = tmp_path / "app"
    sub_dir.mkdir()
    dockerfile = sub_dir / "Dockerfile"
    dockerfile.write_text("FROM python:3.11\n")

    compose = tmp_path / "docker-compose.yml"
    compose.write_text("services:\n  app:\n    build: ./app\n")

    with patch(
        "repo_ops_container.container._fetch_tags",
        return_value=["3.11", "3.12"],
    ):
        changes = check_container(make_container_workspace(tmp_path))

    names = [c.name for c in changes]
    assert any("python" in n for n in names)
    python_c = next(c for c in changes if "python" in c.name)
    assert python_c.to == "3.12"


def test_compose_build_and_image_no_double_check(
    tmp_path: Path, make_container_workspace: Any
) -> None:
    """A service with both build: and image: does not check the same image twice."""
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("FROM nginx:1.25\n")

    compose = tmp_path / "docker-compose.yml"
    compose.write_text("services:\n  web:\n    image: nginx:1.25\n    build: .\n")

    call_count = 0

    def fake_fetch(image: str) -> list[str] | None:
        nonlocal call_count
        if "nginx" in image:
            call_count += 1
            return ["1.25", "1.26"]
        return None

    with patch("repo_ops_container.container._fetch_tags", side_effect=fake_fetch):
        changes = check_container(make_container_workspace(tmp_path))

    # Should deduplicate: nginx:1.25 from compose image: and from Dockerfile
    nginx_changes = [c for c in changes if "nginx" in c.name]
    assert len(nginx_changes) == 1


def test_realm_host_trusted_ignores_registry_port() -> None:
    assert _realm_host_trusted("reg.example.com", "reg.example.com:5000")
    assert not _realm_host_trusted("evil.example", "reg.example.com:5000")


def test_apply_preserves_non_utf8_bytes(tmp_path: Path, make_container_workspace: Any) -> None:
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_bytes(b"# caf\xe9\nFROM nginx:1.25\n")
    with patch("repo_ops_container.container._fetch_tags", return_value=["1.25", "1.27"]):
        apply_container(make_container_workspace(tmp_path))
    assert dockerfile.read_bytes() == b"# caf\xe9\nFROM nginx:1.27\n"


def test_digest_pinned_advancing_tag_digest_failure_is_report_only(
    tmp_path: Path, make_container_workspace: Any
) -> None:
    original = f"FROM nginx:1.25@{_OLD_DIGEST}\n"
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text(original)
    with (
        patch("repo_ops_container.container._fetch_tags", return_value=["1.25", "1.27"]),
        patch("repo_ops_container.container._fetch_manifest_digest", return_value=None),
    ):
        changes = check_container(make_container_workspace(tmp_path))
        apply_container(make_container_workspace(tmp_path))
    assert [c.to for c in changes] == ["[report-only] digest query failed for 1.27"]
    assert dockerfile.read_text() == original


@pytest.mark.parametrize("head", ["405", "no-digest"])
def test_resolve_manifest_digest_falls_back_to_get(head: str) -> None:
    calls: list[str] = []

    def fake_open(url: str, **kw: Any) -> Any:
        method = kw.get("method")
        calls.append(method)
        resp = MagicMock()
        resp.__enter__.return_value = resp
        if method == "HEAD":
            if head == "405":
                raise make_http_error(405)
            resp.headers = {}
        else:
            resp.headers = {"Docker-Content-Digest": "sha256:got"}
        return resp

    with (
        patch("repo_ops_container.container.open_url", side_effect=fake_open),
        patch("repo_ops_container.container._fetch_token_for_registry", return_value=None),
        patch("repo_ops_container.container._resolve_auth_for_host", return_value=None),
    ):
        assert _resolve_manifest_digest("reg.io/a/b", "1") == ("sha256:got", None)
    assert calls == ["HEAD", "GET"]


def test_fetch_tags_returns_none_when_pages_never_end() -> None:
    from repo_ops_container.container import _fetch_tags

    resp = MagicMock()
    resp.__enter__.return_value = resp
    resp.read.return_value = b'{"tags": ["1"]}'
    resp.headers = {"Link": '</v2/a/b/tags/list?last=1>; rel="next"'}

    with (
        patch("repo_ops_container.container.open_url", return_value=resp),
        patch("repo_ops_container.container._fetch_token_for_registry", return_value=None),
        patch("repo_ops_container.container._resolve_auth_for_host", return_value=None),
    ):
        assert _fetch_tags("reg.io/a/b") is None
