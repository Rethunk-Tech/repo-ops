"""Container image pin check/apply for Dockerfile* and compose files.

Design notes
------------
* Discovery: a directory is a container workspace when it contains any of
  ``Dockerfile``, ``Containerfile``, either with a ``.<suffix>``,
  ``*.dockerfile``, ``*.containerfile``, ``compose.yml``/``.yaml``,
  ``docker-compose.yml``/``.yaml``, or ``<name>.compose.yml``/``.yaml``.
* Check (read-only): parses FROM lines and compose ``image:`` values, queries
  the registry over anonymous HTTP (urllib, stdlib-only), returns Change
  objects.  Network failures and non-semver tags are recorded report-only
  (detail string prefix ``[report-only]``).
* Apply: byte-preserving single-line edits — only the tag portion of the
  matched line changes; never reflows.
* SHA-pinned images: for ``image:tag@sha256:...`` pins, the manifest is queried for
  the tag and the Docker-Content-Digest is compared; if it differs the digest
  is updated keeping the same tag (byte-preserving line edit).
* Compose build.dockerfile: compose services with ``build:`` keys have their
  referenced Dockerfile included in discovery/check/apply (deduped by resolved
  path).
* Registry auth: OCI distribution spec bearer-challenge flow (RFC 6750).
  On 401 from /v2/<name>/tags/list, the WWW-Authenticate header is parsed for
  realm/service/scope, then a token is fetched from that realm (anonymous, or
  authenticated when credentials are resolved — see below). Supports
  docker.io (special endpoint mapping), ghcr.io, quay.io, gcr.io,
  mcr.microsoft.com, and any spec-compliant public OCI registry.
* Credential resolution (``_resolve_auth_for_host``), first match wins:
  1. ``auths[host].auth`` in ``~/.docker/config.json`` (or ``$DOCKER_CONFIG``)
     — inline basic-auth, no subprocess.
  2. Docker credential helper — ``docker-credential-<helper> get`` via
     ``credHelpers[host]`` (per-host) or ``credsStore`` (global fallback),
     e.g. ``docker-credential-ecr-login``, ``docker-credential-osxkeychain``.
  3. ECR fallback — for ``<account>.dkr.ecr.<region>.amazonaws.com`` hosts,
     ``aws ecr get-login-password --region <region>`` when the AWS CLI is on
     PATH and no Docker credential helper is configured.
  All subprocess calls are bounded (5s timeout) and failures are swallowed;
  registries that resolve no credentials fall back to anonymous access, and
  any host that still gets 401-after-token is reported read-only (detail
  string prefix ``[report-only]``).
* Verify: digest-check rewritten ``FROM`` / compose ``image:`` refs only
  (HEAD then GET of the tag or digest manifest; no pull, no build). A ref
  that does not resolve fails verify with the ref and registry error named.
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
import random
import re
import subprocess
import threading
import time
import urllib.error
import urllib.parse
from pathlib import Path
from typing import Any

from ruamel.yaml.comments import CommentedMap

from repo_ops_core.filesystem import guarded_write, is_under_root, read_json_file
from repo_ops_core.git import git_repo_for
from repo_ops_core.holds import HoldRule, clamp_failed, resolve_package_hold
from repo_ops_core.http import open_url
from repo_ops_core.version_utils import semver_tuple, version_satisfies_ceiling
from repo_ops_models import REPORT_ONLY_PREFIX, Change, OwnedEdit, Workspace

# ---------------------------------------------------------------------------
# File patterns that signal a container workspace
# ---------------------------------------------------------------------------

# ``Containerfile`` is the Podman/buildah spelling of the same file; a repo that
# uses it is otherwise invisible to every sweep.
_DOCKERFILE_RE = re.compile(
    r"^((Dockerfile|Containerfile)(\..+)?|.+\.(dockerfile|containerfile))$",
    re.IGNORECASE,
)
# The canonical names, Docker's ``compose.override.yaml`` / ``compose.<variant>.yml``
# forms, and the ``<service>.compose.yml`` style used when a repo keeps several
# compose files side by side.
_COMPOSE_RE = re.compile(
    r"^((docker-)?compose(\.[^.]+)*\.(yml|yaml)|.+\.compose\.(yml|yaml))$",
    re.IGNORECASE,
)


def _is_compose_name(name: str) -> bool:
    """Whether *name* is a compose file this checker should scan."""
    return _COMPOSE_RE.match(name) is not None


# ``values.yaml`` / ``values-prod.yml`` beside a ``Chart.yaml`` carry Helm image pins.
_HELM_VALUES_RE = re.compile(r"^values([-_.][^/]*)?\.(yml|yaml)$", re.IGNORECASE)


def _is_helm_values_name(name: str) -> bool:
    return _HELM_VALUES_RE.match(name) is not None


def is_container_file_name(name: str, siblings: set[str]) -> bool:
    """Whether *name* is a scanned container file given its directory's filenames."""
    return bool(
        _DOCKERFILE_RE.match(name)
        or _is_compose_name(name)
        or (_is_helm_values_name(name) and "Chart.yaml" in siblings)
    )


def is_container_workspace(directory: Path) -> bool:
    """True when *directory* has a Dockerfile, compose file, Helm values file or workflow image."""
    with contextlib.suppress(PermissionError, FileNotFoundError):
        names = {e.name for e in directory.iterdir() if e.is_file()}
        if any(is_container_file_name(n, names) for n in names):
            return True
    return bool(workflow_image_files(directory))


def workflow_image_files(directory: Path) -> list[Path]:
    """Workflow files under *directory* with a ``services:`` or ``container:`` image."""
    wf_dir = directory / ".github" / "workflows"
    if not wf_dir.is_dir():
        return []
    return [
        p
        for p in sorted(wf_dir.iterdir())
        if p.suffix in (".yml", ".yaml")
        and p.is_file()
        and is_under_root(directory, p)
        and _parse_workflow_images(p.read_text(encoding="utf-8", errors="replace"))
    ]


def find_container_files(directory: Path) -> list[Path]:
    """Return all Dockerfile/Containerfile and compose files in *directory*.

    Non-recursive.

    Also resolves any Dockerfiles referenced via compose ``build:`` keys and
    adds them to the result (deduped by resolved path).
    """
    found: list[Path] = []
    resolved_paths: set[Path] = set()

    with contextlib.suppress(PermissionError, FileNotFoundError):
        entries = sorted(e for e in directory.iterdir() if e.is_file())
        names = {e.name for e in entries}
        for entry in entries:
            if is_container_file_name(entry.name, names):
                if not is_under_root(directory, entry):
                    continue
                rp = entry.resolve()
                if rp not in resolved_paths:
                    resolved_paths.add(rp)
                    found.append(entry)

    for wf in workflow_image_files(directory):
        rp = wf.resolve()
        if rp not in resolved_paths:
            resolved_paths.add(rp)
            found.append(wf)

    # For each compose file found, also collect referenced build Dockerfiles.
    root = git_repo_for(directory) or directory
    for cf in list(found):
        if _is_compose_name(cf.name):
            for extra in _compose_build_dockerfiles(cf):
                if not is_under_root(root, extra):
                    continue
                rp = extra.resolve()
                if rp not in resolved_paths:
                    resolved_paths.add(rp)
                    found.append(extra)

    return found


# ---------------------------------------------------------------------------
# Compose build.dockerfile resolution
# ---------------------------------------------------------------------------

# Matches «  build: ./path» (short string form)
_COMPOSE_BUILD_STR_RE = re.compile(
    r'^(?P<indent>[ \t]*)build:\s*(?P<path>["\']?[./][^\s"\']+["\']?)\s*$'
)
# Matches «  build:» (block form — next lines have context/dockerfile keys)
_COMPOSE_BUILD_BLOCK_RE = re.compile(r"^(?P<indent>[ \t]*)build:\s*$")
_COMPOSE_CONTEXT_RE = re.compile(r'^[ \t]+context:\s*["\']?(?P<path>[^\s"\']+)["\']?\s*$')
_COMPOSE_DOCKERFILE_RE = re.compile(r'^[ \t]+dockerfile:\s*["\']?(?P<path>[^\s"\']+)["\']?\s*$')


def _compose_build_dockerfiles(compose_path: Path) -> list[Path]:
    """Return Dockerfiles referenced via ``build:`` in *compose_path*.

    Handles:
    - Short string form: ``build: ./context`` → look for Dockerfile in that dir.
    - Mapping form: ``build: { context: ..., dockerfile: ... }``
    """
    base_dir = compose_path.parent
    # Compose resolves ``context`` against the compose file's directory, so
    # ``context: ..`` legitimately reaches a parent — confine to the repository
    # root rather than to the compose file's own directory.
    root = git_repo_for(compose_path) or base_dir
    try:
        text = compose_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []

    results: list[Path] = []
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        str_m = _COMPOSE_BUILD_STR_RE.match(line)
        if str_m:
            # Short string form: build: ./context — default Dockerfile in that dir
            ctx_path = str_m.group("path").strip("\"'")
            ctx_dir = (base_dir / ctx_path).resolve()
            candidate = ctx_dir / "Dockerfile"
            if candidate.is_file() and is_under_root(root, candidate):
                results.append(candidate)
            i += 1
            continue

        block_m = _COMPOSE_BUILD_BLOCK_RE.match(line)
        if block_m:
            # Block form: parse following context/dockerfile lines
            build_indent = block_m.group("indent")
            context_path: str | None = None
            dockerfile_path: str | None = None
            j = i + 1
            while j < len(lines):
                sub = lines[j]
                # Stop when back at same or lesser indentation
                if sub.strip() and not sub.startswith(build_indent + " "):
                    break
                cm = _COMPOSE_CONTEXT_RE.match(sub)
                if cm:
                    context_path = cm.group("path").strip("\"'")
                dm = _COMPOSE_DOCKERFILE_RE.match(sub)
                if dm:
                    dockerfile_path = dm.group("path").strip("\"'")
                j += 1

            # Resolve: context is relative to compose dir; dockerfile is
            # relative to context (or compose dir if no context).
            ctx_dir = base_dir
            if context_path:
                ctx_dir = (base_dir / context_path).resolve()
            if dockerfile_path:
                candidate = (ctx_dir / dockerfile_path).resolve()
            else:
                candidate = ctx_dir / "Dockerfile"

            if candidate.is_file() and is_under_root(root, candidate):
                results.append(candidate)
            i = j
            continue

        i += 1

    return results


# ---------------------------------------------------------------------------
# FROM line parsing
# ---------------------------------------------------------------------------

# Matches FROM lines in Dockerfiles:
#   FROM [--platform=...] <image>[:<tag>][@sha256:<digest>] [AS <stage>]
# Groups: (platform_opt, image_ref, tag_or_none, sha_or_none, stage_or_none)
_FROM_RE = re.compile(
    r"^FROM\s+"
    r"(?:--platform=\S+\s+)?"  # optional --platform=...
    r"(?P<image>[^\s@#]+)"  # image[:tag], including host:port/repo
    r"(?:@(?P<sha>sha256:[0-9a-fA-F]+))?"  # optional @sha256:...
    r"(?:\s+AS\s+\S+)?"  # optional AS <stage>
    r"(?:\s*#.*)?"  # optional trailing comment
    r"\s*$",
    re.IGNORECASE,
)

# Reserved identifiers that are not real image names
_SCRATCH_NAMES = frozenset({"scratch"})

# ``COPY --from=<stage|image|index>`` pulls either an earlier build stage or an
# image the Dockerfile never names in a FROM, so a bun binary copied straight
# out of ``oven/bun`` is invisible to a FROM-only parser.
_COPY_FROM_RE = re.compile(r"^\s*COPY\s+(?:--\S+\s+)*--from=(?P<ref>[^\s]+)", re.IGNORECASE)


def _split_image_tag(ref: str) -> tuple[str, str | None]:
    """Split ``host:port/repo:tag`` on the tag colon, not a registry port."""
    slash = ref.rfind("/")
    colon = ref.rfind(":")
    if colon > slash:
        return ref[:colon], ref[colon + 1 :]
    return ref, None


def _split_ref(ref: str) -> tuple[str, str | None, str | None]:
    """Split ``image[:tag][@sha256:...]`` into its three parts."""
    image_tag, _, sha = ref.partition("@")
    image, tag = _split_image_tag(image_tag)
    return image, tag, sha or None


def _parse_from_lines(text: str) -> list[dict[str, Any]]:
    """Parse the image refs a Dockerfile pins, FROM lines and ``COPY --from``.

    Returns a list of dicts with keys:
      line_no (int), image (str), tag (str|None), sha (str|None),
      is_stage_ref (bool)

    Stage references (``FROM <previously-defined-stage>``, ``COPY --from=<stage>``
    and the numeric ``--from=0`` form) are flagged ``is_stage_ref=True`` and
    should be skipped.
    """
    results: list[dict[str, Any]] = []
    defined_stages: set[str] = set()

    for i, raw_line in enumerate(text.splitlines(), 1):
        line = raw_line.strip()
        copy_m = _COPY_FROM_RE.match(line)
        if copy_m:
            image, tag, sha = _split_ref(copy_m.group("ref"))
            is_stage = (
                image.isdigit()
                or image.lower() in _SCRATCH_NAMES
                or image.lower() in defined_stages
            )
            # A bare ``--from=name`` with no tag is far more likely a stage than
            # a library image, and no tag means nothing to bump anyway.
            if not is_stage and (tag or sha):
                results.append(
                    {
                        "line_no": i,
                        "image": image,
                        "tag": tag,
                        "sha": sha,
                        "is_stage_ref": False,
                    }
                )
            continue
        if not line.upper().startswith("FROM"):
            continue
        m = _FROM_RE.match(line)
        if not m:
            continue
        image, tag = _split_image_tag(m.group("image"))
        sha = m.group("sha")

        is_stage_ref = image.lower() in _SCRATCH_NAMES or image.lower() in defined_stages
        # Trailing comments must not drop the stage; the next FROM <stage> is a ref.
        alias_m = re.search(r"\bAS\s+(\S+)\s*$", line.split("#", 1)[0].rstrip(), re.IGNORECASE)
        if alias_m:
            defined_stages.add(alias_m.group(1).lower())
        results.append(
            {
                "line_no": i,
                "image": image,
                "tag": tag,
                "sha": sha,
                "is_stage_ref": is_stage_ref,
            }
        )

    return results


# ---------------------------------------------------------------------------
# Compose image: value parsing
# ---------------------------------------------------------------------------

# Matches «image: nginx:1.25-alpine» or «image: "nginx:1.25"»
_COMPOSE_IMAGE_RE = re.compile(
    r'^(?P<indent>[ \t]*)image:\s*(?:&(?P<anchor>\S+)\s+)?["\']?'
    r'(?P<image>[^\s@"\'#*]+)'
    r"(?:@(?P<sha>sha256:[0-9a-fA-F]+))?"
    r'["\']?'
    r"(?:\s*#.*)?"
    r"\s*$"
)


# ``key: &anchor image:tag@sha`` — an anchored image string defined outside an
# ``image:`` key (an ``x-images`` block) and reused as ``image: *anchor``.
_COMPOSE_ANCHOR_RE = re.compile(
    r'^(?P<indent>[ \t]*)[\w.-]+:\s*&(?P<anchor>\S+)\s+["\']?'
    r'(?P<image>[^\s@"\'#*]+)'
    r"(?:@(?P<sha>sha256:[0-9a-fA-F]+))?"
    r'["\']?'
    r"(?:\s*#.*)?"
    r"\s*$"
)
_COMPOSE_ALIAS_RE = re.compile(r"^[ \t]*image:\s*\*(?P<anchor>[^\s#]+)")


def _parse_compose_images(text: str) -> list[dict[str, Any]]:
    """Parse ``image:`` lines in a compose file.

    Returns dicts with: line_no, image, tag, sha (same shape as _parse_from_lines).
    is_stage_ref is always False for compose images.  An ``image: *alias`` is
    reported once, at its anchor's definition line.  A ``${VAR:-image}`` value
    is chosen at deploy time, so it is not a pin and is skipped.
    """
    lines = text.splitlines()
    aliased = {m.group("anchor") for line in lines if (m := _COMPOSE_ALIAS_RE.match(line))}
    results: list[dict[str, Any]] = []
    for i, line in enumerate(lines, 1):
        m = _COMPOSE_IMAGE_RE.match(line)
        if not m:
            m = _COMPOSE_ANCHOR_RE.match(line)
            if not m or m.group("anchor") not in aliased:
                continue
        if "${" in m.group("image"):
            continue
        image, tag = _split_image_tag(m.group("image"))
        sha = m.group("sha")
        results.append(
            {
                "line_no": i,
                "image": image,
                "tag": tag,
                "sha": sha,
                "is_stage_ref": False,
            }
        )
    return results


# ---------------------------------------------------------------------------


def _helm_image_blocks(doc: Any) -> list[tuple[Any, dict[str, Any]]]:
    """Every ``{repository, tag[, registry][, digest]}`` mapping in a values document.

    Covers ``image:`` blocks at any depth (one per component). A block whose
    repository or tag is templated, empty or not a string is not a pin and is skipped.
    """
    found: list[tuple[Any, dict[str, Any]]] = []

    def walk(node: Any) -> None:
        if isinstance(node, CommentedMap):
            repo, tag = node.get("repository"), node.get("tag")
            reg, digest = node.get("registry"), node.get("digest")
            if isinstance(repo, str) and isinstance(tag, str) and repo and tag:
                image = f"{reg}/{repo}" if isinstance(reg, str) and reg else repo
                sha = digest if isinstance(digest, str) and digest.startswith("sha256:") else None
                if "{{" not in image + tag:
                    ref = {
                        "line_no": node.lc.key("tag")[0] + 1,
                        "image": image,
                        "tag": tag,
                        "sha": sha,
                        "is_stage_ref": False,
                    }
                    found.append((node, ref))
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(doc)
    return found


def _load_helm_values(path: Path) -> Any:
    from ruamel.yaml import YAMLError

    from repo_ops_core.filesystem import round_trip_yaml

    try:
        return round_trip_yaml().load(path.read_text(encoding="utf-8", errors="replace"))
    except YAMLError:
        return None


def _parse_workflow_images(text: str) -> list[dict[str, Any]]:
    """Images under ``jobs.*.services.*.image`` and ``jobs.*.container`` of a workflow.

    ``${{ ... }}`` values are resolved at run time, so they are not pins.
    """
    # Round-trip parsing is slow and discovery reads every workflow; few of them name an image.
    if "container" not in text and "services" not in text:
        return []
    from ruamel.yaml import YAMLError

    from repo_ops_core.filesystem import round_trip_yaml

    try:
        doc = round_trip_yaml().load(text)
    except YAMLError:
        return []
    jobs = doc.get("jobs") if isinstance(doc, dict) else None
    results: list[dict[str, Any]] = []

    def add(node: Any, key: str) -> None:
        value = node.get(key)
        if not isinstance(value, str) or "${{" in value:
            return
        image, tag, sha = _split_ref(value.strip())
        results.append(
            {
                "line_no": node.lc.value(key)[0] + 1,
                "image": image,
                "tag": tag,
                "sha": sha,
                "is_stage_ref": False,
            }
        )

    for job in jobs.values() if isinstance(jobs, dict) else ():
        if not isinstance(job, dict):
            continue
        container = job.get("container")
        if isinstance(container, dict):
            add(container, "image")
        else:
            add(job, "container")
        services = job.get("services")
        for svc in services.values() if isinstance(services, dict) else ():
            if isinstance(svc, dict):
                add(svc, "image")
    return results


def _is_workflow_path(path: Path) -> bool:
    return path.parent.name == "workflows" and path.parent.parent.name == ".github"


def _parse_image_refs(path: Path) -> list[dict[str, Any]]:
    """Parse image references from *path* (Dockerfile, compose or Helm values)."""
    name = path.name.lower()
    if _is_helm_values_name(name) and not _is_compose_name(name):
        return [ref for _, ref in _helm_image_blocks(_load_helm_values(path))]
    text = path.read_text(encoding="utf-8", errors="replace")
    if _is_workflow_path(path):
        return _parse_workflow_images(text)
    if _is_compose_name(name) or "compose" in name:
        return _parse_compose_images(text)
    return _parse_from_lines(text)


# ---------------------------------------------------------------------------
# Registry HTTP client (stdlib urllib)
# ---------------------------------------------------------------------------

_REGISTRY_TIMEOUT = 10  # seconds

# OCI manifest media types for digest HEAD/GET
_MANIFEST_ACCEPT = ", ".join(
    [
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    ]
)

# docker.io special endpoint mapping
_DOCKER_IO_ALIASES = frozenset(
    {"docker.io", "index.docker.io", "registry.docker.io", "registry-1.docker.io"}
)
_DOCKER_REGISTRY_HOST = "registry-1.docker.io"
_DOCKER_AUTH_REALM = "https://auth.docker.io/token"
_DOCKER_AUTH_SERVICE = "registry.docker.io"
# A registry token lives at least 60 s (the distribution spec's default); a sweep outlasts it.
_REGISTRY_TOKEN_REUSE_S = 45
_registry_tokens: dict[tuple[str, str], tuple[str, float]] = {}
_manifest_digests: dict[tuple[str, str], tuple[str | None, str | None]] = {}
_registry_locks: dict[tuple[str, ...], threading.Lock] = {}
_registry_locks_guard = threading.Lock()


def _registry_lock(key: tuple[str, ...]) -> threading.Lock:
    with _registry_locks_guard:
        return _registry_locks.setdefault(key, threading.Lock())


def _retryable_registry_error(exc: Exception) -> bool:
    if isinstance(exc, urllib.error.HTTPError):
        return 500 <= exc.code < 600
    if isinstance(exc, TimeoutError):
        return True
    return isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, TimeoutError)


def _registry_backoff() -> None:
    time.sleep(random.uniform(0.025, 0.075))  # noqa: S311 - jitter, not security


def _normalize_docker_image(image: str) -> tuple[str, str]:
    """Return (registry_host, repo_path) for an image reference.

    Examples:
      ``nginx``            → (``registry-1.docker.io``, ``library/nginx``)
      ``user/app``         → (``registry-1.docker.io``, ``user/app``)
      ``ghcr.io/org/img``  → (``ghcr.io``, ``org/img``)
    """
    # Detect registry prefix: contains a dot or colon before the first slash,
    # or is a known docker.io alias.
    slash = image.find("/")
    if slash != -1:
        prefix = image[:slash]
        rest = image[slash + 1 :]
        # Is it a host-like prefix? (contains a dot, colon, or is "localhost")
        if "." in prefix or ":" in prefix or prefix == "localhost":
            host = prefix
            if host in _DOCKER_IO_ALIASES:
                # docker.io library images: docker.io/nginx → library/nginx
                if "/" not in rest:
                    return _DOCKER_REGISTRY_HOST, f"library/{rest}"
                return _DOCKER_REGISTRY_HOST, rest
            return host, rest
        # No dot/colon: user/image on docker.io
        return _DOCKER_REGISTRY_HOST, image

    # No slash at all — official library image on docker.io
    return _DOCKER_REGISTRY_HOST, f"library/{image}"


# ---------------------------------------------------------------------------
# Docker config.json credential helpers
# ---------------------------------------------------------------------------


def _docker_config_path() -> Path:
    """Return the path to ~/.docker/config.json (or $DOCKER_CONFIG/config.json)."""
    docker_config_env = os.environ.get("DOCKER_CONFIG", "")
    if docker_config_env:
        return Path(docker_config_env) / "config.json"
    return Path.home() / ".docker" / "config.json"


def _load_docker_config() -> dict[str, Any]:
    """Load ~/.docker/config.json; return empty dict on any error."""
    cfg_path = _docker_config_path()
    return read_json_file(cfg_path) or {}


def _docker_config_host_keys(host: str) -> list[str]:
    """Candidate ``auths`` / ``credHelpers`` keys for *host*.

    Docker Hub normalizes to ``registry-1.docker.io`` for OCI calls, but
    config.json commonly keys helpers/auths as ``docker.io`` or
    ``https://index.docker.io/v1/``.
    """
    candidates = [host]
    if host == _DOCKER_REGISTRY_HOST:
        candidates += [*_DOCKER_IO_ALIASES, "https://index.docker.io/v1/"]
    return candidates


def _cred_helper_get_server(host: str) -> str:
    """Registry URL passed on stdin to ``docker-credential-* get``.

    Docker Hub helpers expect the canonical Hub login URL, not the OCI host.
    """
    if host == _DOCKER_REGISTRY_HOST or host in _DOCKER_IO_ALIASES:
        return "https://index.docker.io/v1/"
    return host


def _basic_auth_for_host(host: str) -> str | None:
    """Return ``Authorization: Basic <b64>`` value for *host* from docker config.

    Only handles the ``auths[host].auth`` (base64 user:pass) entry.
    Credential helpers are resolved separately by ``_resolve_auth_for_host``.
    Returns None when no matching entry, no ``auth`` key, or only a helper.
    """
    cfg = _load_docker_config()
    auths: Any = cfg.get("auths", {})
    if not isinstance(auths, dict):
        return None

    for key in _docker_config_host_keys(host):
        entry = auths.get(key)
        if not isinstance(entry, dict):
            # Try with https:// prefix (some tools store that way)
            entry = auths.get(f"https://{key}")
            if not isinstance(entry, dict):
                continue
        auth_b64: Any = entry.get("auth")
        if auth_b64 and isinstance(auth_b64, str):
            return f"Basic {auth_b64}"

    return None


# ---------------------------------------------------------------------------
# Credential-helper resolution (ECR, docker-credential-* helpers)
# ---------------------------------------------------------------------------

# Timeout for credential helper subprocesses (kept short; helpers should be fast).
_CRED_HELPER_TIMEOUT = 5  # seconds

# ECR registry hostname pattern: <account>.dkr.ecr.<region>.amazonaws.com
_ECR_HOST_RE = re.compile(r"^(?P<account>\d+)\.dkr\.ecr\.(?P<region>[a-z0-9-]+)\.amazonaws\.com$")


def _ecr_region_for_host(host: str) -> str | None:
    """Return the AWS region for an ECR registry host, or None if not ECR."""
    m = _ECR_HOST_RE.match(host)
    return m.group("region") if m else None


def _cred_helper_name_for_host(host: str) -> str | None:
    """Return the Docker credential helper name configured for *host*, or None.

    Checks ``credHelpers[host]`` first (per-host override, including Docker Hub
    aliases when *host* is ``registry-1.docker.io``), then ``credsStore``
    (global fallback).  Returns the bare helper name *without* the
    ``docker-credential-`` prefix (e.g. ``"ecr-login"``, ``"osxkeychain"``).
    Returns None when neither key is configured.
    """
    cfg = _load_docker_config()
    cred_helpers: Any = cfg.get("credHelpers", {})
    if isinstance(cred_helpers, dict):
        for key in _docker_config_host_keys(host):
            helper = cred_helpers.get(key)
            if isinstance(helper, str) and helper:
                return helper
            # Try with https:// prefix (some tools store that way)
            helper = cred_helpers.get(f"https://{key}")
            if isinstance(helper, str) and helper:
                return helper
    creds_store: Any = cfg.get("credsStore")
    if isinstance(creds_store, str) and creds_store:
        return creds_store
    return None


def _run_cred_helper(helper_name: str, host: str) -> str | None:
    """Run ``docker-credential-<helper> get`` and return a ``Basic`` auth value.

    Docker credential-helper protocol (per spec):
    - stdin:  the registry hostname (plain hostname, no ``https://``)
    - stdout: JSON ``{"Username": "...", "Secret": "..."}``

    Returns ``"Basic <b64(user:secret)>"`` on success, None on any failure
    (binary absent, non-zero exit, bad JSON, empty fields).  All errors are
    swallowed so callers fall back gracefully to anonymous access.
    """
    binary = f"docker-credential-{helper_name}"
    try:
        proc = subprocess.run(
            [binary, "get"],
            input=host,
            capture_output=True,
            text=True,
            timeout=_CRED_HELPER_TIMEOUT,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return None
    if proc.returncode != 0:
        return None
    try:
        data = json.loads(proc.stdout)
        username = str(data.get("Username") or "")
        secret = str(data.get("Secret") or "")
        if not username or not secret:
            return None
        b64 = base64.b64encode(f"{username}:{secret}".encode()).decode()
        return f"Basic {b64}"
    except (json.JSONDecodeError, ValueError):
        return None


def _ecr_get_login_password(region: str) -> str | None:
    """Obtain ECR credentials via ``aws ecr get-login-password --region <region>``.

    Alternative path when ``docker-credential-ecr-login`` is absent but the
    AWS CLI is available.  ECR username is always ``"AWS"``.

    Returns ``"Basic <b64(AWS:password)>"`` on success, None on any error.
    Failures are swallowed so the caller falls back to anonymous access.
    """
    try:
        proc = subprocess.run(
            ["aws", "ecr", "get-login-password", "--region", region],
            capture_output=True,
            text=True,
            timeout=_CRED_HELPER_TIMEOUT,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return None
    if proc.returncode != 0:
        return None
    password = proc.stdout.strip()
    if not password:
        return None
    b64 = base64.b64encode(f"AWS:{password}".encode()).decode()
    return f"Basic {b64}"


def _resolve_auth_for_host(host: str) -> str | None:
    """Return the best ``Authorization: Basic <b64>`` value for *host*.

    Resolution order (first non-None result wins):

    1. ``auths[host].auth`` in docker config.json — the existing in-process
       path; no subprocess spawned.
    2. ``docker-credential-<helper> get`` via ``credHelpers[host]`` or
       ``credsStore`` from docker config.json.
    3. ``aws ecr get-login-password`` when *host* is an ECR endpoint — used
       when no Docker credential helper is wired but the AWS CLI is available.

    All subprocess calls are bounded by ``_CRED_HELPER_TIMEOUT`` and swallowed
    on failure, so the caller always falls back to anonymous / bearer-only
    access gracefully.
    """
    # 1. Inline auth (no subprocess)
    auth = _basic_auth_for_host(host)
    if auth:
        return auth

    # 2. Docker credential helper (opt-in: only when helper is configured)
    helper = _cred_helper_name_for_host(host)
    if helper:
        auth = _run_cred_helper(helper, _cred_helper_get_server(host))
        if auth:
            return auth

    # 3. ECR fallback via aws CLI (opt-in: only for ECR hosts + aws on PATH)
    region = _ecr_region_for_host(host)
    if region:
        auth = _ecr_get_login_password(region)
        if auth:
            return auth

    return None


# ---------------------------------------------------------------------------
# Generic OCI bearer-challenge token fetch
# ---------------------------------------------------------------------------


def _parse_www_authenticate(header_value: str) -> dict[str, str]:
    """Parse a ``WWW-Authenticate: Bearer realm=...,service=...,scope=...`` header.

    Returns a dict with the parsed key=value pairs (realm, service, scope).
    """
    # Strip "Bearer " prefix
    value = re.sub(r"^Bearer\s+", "", header_value, flags=re.IGNORECASE)
    result: dict[str, str] = {}
    # Parse key="value" or key=value pairs
    for m in re.finditer(r'(\w+)=(?:"([^"]*)"|([\w:/.@%-]+))', value):
        key = m.group(1)
        val = m.group(2) if m.group(2) is not None else m.group(3)
        result[key] = val
    return result


def _realm_host_trusted(realm_host: str, registry_host: str) -> bool:
    """True when a WWW-Authenticate realm host may be contacted for *registry_host*.

    Same-host realms are accepted. Docker Hub's token service is the one
    hardcoded third-party host (not taken from a challenge).
    """
    if realm_host.lower() == registry_host.split(":")[0].lower():
        return True
    return registry_host == _DOCKER_REGISTRY_HOST and realm_host.lower() == "auth.docker.io"


def _fetch_bearer_token(
    realm: str,
    service: str,
    scope: str,
    basic_auth: str | None = None,
    *,
    registry_host: str,
) -> str | None:
    """Fetch a bearer token from *realm* for *service*/*scope*.

    Uses anonymous access unless *basic_auth* is provided (``Basic <b64>``).
    The realm must be https and its host must match *registry_host* (Docker
    Hub's ``auth.docker.io`` is the sole exception). Stored Basic is never
    sent to any other host.
    """
    parsed = urllib.parse.urlparse(realm)
    realm_host = (parsed.hostname or "").lower()
    if parsed.scheme.lower() != "https" or not _realm_host_trusted(realm_host, registry_host):
        return None
    # Built manually (not via urllib.parse.urlencode(..., quote_via=...)) so
    # both space-as-%20 (not quote_plus's "+") and the exact `quote()` safe=""
    # encoding stay explicit, without fighting typeshed's overloaded
    # `_QuoteVia` protocol for a plain function reference.
    params = "&".join(
        f"{urllib.parse.quote(k, safe='')}={urllib.parse.quote(v, safe='')}"
        for k, v in {"service": service, "scope": scope}.items()
    )
    url = f"{realm}?{params}"
    headers: dict[str, str] = {"Accept": "application/json"}
    if basic_auth and _realm_host_trusted(realm_host, registry_host):
        headers["Authorization"] = basic_auth
    try:
        with open_url(
            url, headers=headers, timeout=_REGISTRY_TIMEOUT, allowed_host=realm_host
        ) as resp:
            data: dict[str, Any] = json.loads(resp.read())
            token = data.get("token") or data.get("access_token")
            return str(token) if token else None
    except Exception:
        return None


def _fetch_token_for_registry(host: str, repo: str, basic_auth: str | None) -> str | None:
    scope = f"repository:{repo}:pull"
    key = (host, scope)
    with _registry_lock(key):
        token, fetched = _registry_tokens.get(key, (None, 0.0))
        if token and time.monotonic() - fetched < _REGISTRY_TOKEN_REUSE_S:
            return token
        token = _download_token_for_registry(host, repo, basic_auth)
        if token:
            _registry_tokens[key] = (token, time.monotonic())
        return token


def _download_token_for_registry(host: str, repo: str, basic_auth: str | None) -> str | None:
    """Fetch an anonymous/basic-auth bearer token using the OCI challenge flow.

    For docker.io: uses the known auth endpoint directly (avoids an extra RTT).
    For all other registries: does the standard 401 challenge probe on /v2/.
    """
    if host == _DOCKER_REGISTRY_HOST:
        scope = f"repository:{repo}:pull"
        return _fetch_bearer_token(
            _DOCKER_AUTH_REALM,
            _DOCKER_AUTH_SERVICE,
            scope,
            basic_auth,
            registry_host=host,
        )

    # Generic: probe /v2/ to trigger the 401 challenge.
    probe_url = f"https://{host}/v2/"
    try:
        with open_url(
            probe_url,
            headers={"Accept": "application/json"},
            timeout=_REGISTRY_TIMEOUT,
        ):
            # 200 OK → no auth needed (unauthenticated push, rare)
            return None
    except urllib.error.HTTPError as exc:
        if exc.code != 401:
            return None
        www_auth = exc.headers.get("WWW-Authenticate", "") if exc.headers else ""
        if not www_auth:
            return None
        params = _parse_www_authenticate(www_auth)
        realm = params.get("realm", "")
        service = params.get("service", host)
        # Scope comes from the repo being queried, never from the challenge: the
        # probe is against /v2/, which is not repo-specific, so a registry can
        # only answer with a placeholder. ghcr.io returns a literal
        # `repository:user/image:pull`, and a token minted for that grants no
        # access to the real repo — every ghcr.io digest refresh failed closed.
        scope = f"repository:{repo}:pull"
        if not realm:
            return None
        return _fetch_bearer_token(realm, service, scope, basic_auth, registry_host=host)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Tags fetch (generic registry)
# ---------------------------------------------------------------------------


_MAX_TAG_PAGES = 50
_LINK_NEXT_RE = re.compile(r'<([^>]+)>\s*;[^,]*rel="?next"?')


_tag_lists: dict[str, list[str]] = {}


def _fetch_tags(image: str) -> list[str] | None:
    """Tags for *image*, fetched once per run; a failed fetch is not cached, so it retries."""
    cached = _tag_lists.get(image)
    if cached is not None:
        return cached
    with _registry_lock(("tags", image)):
        cached = _tag_lists.get(image)
        if cached is not None:
            return cached
        tags = _download_tags(image)
        if tags is not None:
            _tag_lists[image] = tags
        return tags


def _download_tags(image: str) -> list[str] | None:
    """Fetch available tags for *image* from its registry.

    Returns None on any error (caller treats as report-only).

    Supports any OCI distribution-spec compliant registry using the standard
    bearer-challenge flow.  docker.io's ``library/`` normalization and
    ``registry-1`` endpoint mapping are preserved.  For private registries
    (ECR, credential-helper-backed) ``_resolve_auth_for_host`` is called to
    obtain credentials before the bearer-challenge flow.
    """
    host, repo = _normalize_docker_image(image)
    basic_auth = _resolve_auth_for_host(host)

    token = _fetch_token_for_registry(host, repo, basic_auth)

    headers: dict[str, str] = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    elif basic_auth:
        headers["Authorization"] = basic_auth

    for attempt in range(2):
        url: str | None = f"https://{host}/v2/{repo}/tags/list?n=1000"
        tags: list[str] = []
        try:
            for _ in range(_MAX_TAG_PAGES):
                if url is None:
                    break
                with open_url(
                    url,
                    headers=headers,
                    timeout=_REGISTRY_TIMEOUT,
                    allowed_host=host.split(":")[0],
                ) as resp:
                    page = json.loads(resp.read()).get("tags")
                    if not isinstance(page, list):
                        return tags or None
                    tags.extend(str(t) for t in page)
                    m = _LINK_NEXT_RE.search(resp.headers.get("Link") or "")
                    url = urllib.parse.urljoin(url, m.group(1)) if m else None
            # An incomplete list could make a stale tag look latest.
            return tags if url is None else None
        except Exception as exc:
            if attempt == 0 and _retryable_registry_error(exc):
                _registry_backoff()
                continue
            return None
    return None


# ---------------------------------------------------------------------------
# Digest refresh (OCI manifest HEAD/GET)
# ---------------------------------------------------------------------------


def _network_error_text(exc: BaseException) -> str:
    """Name a transport failure as network/offline rather than a registry status."""
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    return f"network error: {reason}"


def _resolve_manifest_digest(image: str, tag: str) -> tuple[str | None, str | None]:
    key = (image, tag)
    if key in _manifest_digests:
        return _manifest_digests[key]
    with _registry_lock(("manifest", image, tag)):
        if key in _manifest_digests:
            return _manifest_digests[key]
        result = _download_manifest_digest(image, tag)
        _manifest_digests[key] = result
        return result


def _download_manifest_digest(image: str, tag: str) -> tuple[str | None, str | None]:
    """HEAD/GET the manifest for *image*:*tag* and return ``(digest, error)``.

    *tag* may also be a digest (``sha256:...``). Anonymous bearer token is
    fetched when the registry challenges. Bounded timeout; no pull.
    """
    host, repo = _normalize_docker_image(image)
    basic_auth = _resolve_auth_for_host(host)
    token = _fetch_token_for_registry(host, repo, basic_auth)

    headers: dict[str, str] = {"Accept": _MANIFEST_ACCEPT}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    elif basic_auth:
        headers["Authorization"] = basic_auth

    url = f"https://{host}/v2/{repo}/manifests/{tag}"
    last_err: str | None = None
    for method in ("HEAD", "GET"):
        for attempt in range(2):
            try:
                with open_url(
                    url, headers=headers, method=method, timeout=_REGISTRY_TIMEOUT
                ) as resp:
                    digest = resp.headers.get("Docker-Content-Digest", "")
                    if digest:
                        return str(digest), None
                    last_err = "registry error: missing Docker-Content-Digest"
                    if method == "HEAD":
                        break
                    return None, last_err
            except urllib.error.HTTPError as exc:
                if attempt == 0 and 500 <= exc.code < 600:
                    _registry_backoff()
                    continue
                if method == "HEAD" and exc.code in (404, 405):
                    last_err = f"registry error: HTTP {exc.code}"
                    break
                return None, f"registry error: HTTP {exc.code}"
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                if attempt == 0 and _retryable_registry_error(exc):
                    _registry_backoff()
                    continue
                return None, _network_error_text(exc)
            except Exception as exc:
                return None, _network_error_text(exc)
    return None, last_err or "registry error: manifest not resolved"


def _fetch_manifest_digest(image: str, tag: str) -> str | None:
    """HEAD the manifest for *image*:*tag* and return the Docker-Content-Digest.

    Returns None on any error (caller treats as report-only).
    Uses the same auth flow as _fetch_tags (including credential helpers).
    """
    digest, _err = _resolve_manifest_digest(image, tag)
    return digest


# ---------------------------------------------------------------------------
# Semver + suffix-aware latest resolution
# ---------------------------------------------------------------------------

# Any number of ``-part`` suffixes: ``24-bookworm-slim`` is a versioned tag whose
# suffix is the whole ``-bookworm-slim`` tail, not a tag with no version at all.
# A v prefix counts only with a dotted version: bare ``v1`` is a rolling major tag.
_SEMVER_SUFFIX_RE = re.compile(
    r"^(?:v(?=\d+\.\d))?(?P<version>\d+(?:\.\d+)*)(?P<suffix>(?:-[\w.]+)+)?$"
)

_NON_SEMVER_TAGS = frozenset({"latest", "stable", "edge", "nightly", "main", "master"})


def _extract_suffix(tag: str) -> str | None:
    """Return the suffix portion of *tag* (e.g. ``-alpine``, ``-slim``), or None."""
    m = _SEMVER_SUFFIX_RE.match(tag)
    if m:
        return m.group("suffix") or ""
    return None


def _is_pinnable_image_tag(tag: str) -> bool:
    return bool(_SEMVER_SUFFIX_RE.match(tag)) and tag not in _NON_SEMVER_TAGS


def _is_node_image(image: str) -> bool:
    return _normalize_docker_image(image)[1] == "library/node"


def _node_lts_major() -> int | None:
    """Newest Node LTS major, or None to leave tags unrestricted.

    Node publishes image tags for every release line, Current majors included,
    so without this cap a node image jumps to a major the runtime cannot use yet.
    The release index is read through ``toolchains``' seam so there is one Node
    lookup path; an unreachable index leaves node pins as they were.
    """
    from repo_ops_upgrade import toolchains

    latest = toolchains._latest_node("")
    return semver_tuple(latest)[0] if latest else None


def _resolve_latest_tag(
    current_tag: str,
    available_tags: list[str],
    major: int | None = None,
) -> str | None:
    """Return the best candidate tag for *current_tag* from *available_tags*.

    Matching strategy:
    - Candidates must share the same suffix (e.g. ``-alpine``, ``-slim``, or
      bare numeric) as *current_tag*.
    - The best across all majors wins, unless *major* pins the search to that
      major.
    - Returns None if no suitable candidate is found or *current_tag* is
      non-semver (report-only caller).
    """
    if not _is_pinnable_image_tag(current_tag):
        return None

    suffix = _extract_suffix(current_tag)
    if suffix is None:
        return None

    try:
        ver_part = current_tag[: len(current_tag) - len(suffix)] if suffix else current_tag
        current_tup = semver_tuple(ver_part)
    except Exception:
        return None

    # Build candidate list: same suffix and precision, semver-parseable
    candidates: list[tuple[tuple[int, ...], str]] = []
    for t in available_tags:
        if not _is_pinnable_image_tag(t):
            continue
        t_suffix = _extract_suffix(t)
        if t_suffix != suffix or t.startswith("v") != current_tag.startswith("v"):
            continue
        try:
            ver_part = t[: len(t) - len(suffix)] if suffix else t
            tup = semver_tuple(ver_part)
        except (ValueError, IndexError):
            continue
        if major is not None and tup[0] != major:
            continue
        if _is_date_snapshot(tup) or len(tup) != len(current_tup):
            continue
        candidates.append((tup, t))

    if not candidates:
        return None

    candidates.sort(key=lambda x: x[0], reverse=True)

    best_tup, best_tag = candidates[0]

    if best_tup <= current_tup:
        return None  # already at latest

    return best_tag


# ---------------------------------------------------------------------------
# Package version-ceiling ("hold") rules
# ---------------------------------------------------------------------------


def _resolve_container_hold(ws: Workspace, package: str) -> HoldRule | None:
    """Return the active container hold for *package*, if any."""
    target = _canonical_hold_package(package)
    rule = resolve_package_hold(ws, target)
    if rule is not None:
        return rule
    # [[hold]] package may be the short name, canonical name, or registry-qualified name.
    host, repo = _normalize_docker_image(package)
    if host != _DOCKER_REGISTRY_HOST:
        return None
    seen = {target}
    short = repo.removeprefix("library/")
    for alt in (repo, short, f"docker.io/{short}"):
        if alt in seen:
            continue
        seen.add(alt)
        rule = resolve_package_hold(ws, alt)
        if rule is not None:
            return rule
    return None


def _canonical_hold_package(package: str) -> str:
    """Return the stable package key used for container hold matching."""
    host, repo = _normalize_docker_image(package)
    if host == _DOCKER_REGISTRY_HOST:
        host = "docker.io"
    return f"{host}/{repo}"


def _tag_version_for_hold(tag: str) -> str | None:
    match = _SEMVER_SUFFIX_RE.match(tag)
    return match.group("version") if match else None


def _target_within_hold(ws: Workspace, package: str, target_tag: str) -> bool:
    """Return whether a semver tag target is allowed by its active hold."""
    rule = _resolve_container_hold(ws, package)
    tag_version = _tag_version_for_hold(target_tag)
    from repo_ops_core.holds import target_within_hold

    return tag_version is None or target_within_hold(tag_version, rule)


def _is_date_snapshot(tup: tuple[int, ...]) -> bool:
    """A one-part tag of 8+ digits is a date snapshot (alpine:20261128), not a release."""
    return len(tup) == 1 and tup[0] >= 10_000_000


def _resolve_hold_tag_target(current_tag: str, tags: list[str], rule: HoldRule) -> str | None:
    """Return the highest tag at or below *rule* (lower when *current_tag* is over it, higher when under), else None."""
    current_version = _tag_version_for_hold(current_tag)
    if current_version is None:
        return None
    try:
        current_tup = semver_tuple(current_version)
    except Exception:
        return None
    suffix = _extract_suffix(current_tag)
    if suffix is None:
        return None
    candidates: list[tuple[tuple[int, ...], str]] = []
    for tag in tags:
        if (
            not _is_pinnable_image_tag(tag)
            or _extract_suffix(tag) != suffix
            or tag.startswith("v") != current_tag.startswith("v")
        ):
            continue
        tag_version = _tag_version_for_hold(tag)
        if tag_version is None:
            continue
        tag_tup = semver_tuple(tag_version)
        if _is_date_snapshot(tag_tup) or len(tag_tup) != len(current_tup):
            continue
        if version_satisfies_ceiling(tag_version, rule.max_version):
            candidates.append((tag_tup, tag))

    if not candidates:
        return None
    target_tup, target_tag = max(candidates, key=lambda item: (item[0], item[1]))
    above = not version_satisfies_ceiling(current_version, rule.max_version)
    # Over the ceiling the target must be lower; within it, higher.
    if (target_tup >= current_tup) if above else (target_tup <= current_tup):
        return None
    return target_tag


# ---------------------------------------------------------------------------
# Check
# ---------------------------------------------------------------------------


def _resolve_tag_target(ws: Workspace, image: str, tag: str) -> tuple[str | None, str | None]:
    """Resolve the tag *image*:*tag* should move to.

    Returns ``(target_tag, None)`` when a move is available, ``(None, None)``
    when the tag is already current, and ``(None, reason)`` when the pin is
    not actionable and the caller should emit a report-only change.
    """
    if not _is_pinnable_image_tag(tag):
        return None, "non-semver tag; manual review required"

    available = _fetch_tags(image)
    if available is None:
        return None, "registry query failed"

    rule = _resolve_container_hold(ws, image)
    latest = _resolve_latest_tag(
        tag, available, _node_lts_major() if _is_node_image(image) else None
    )
    if rule is not None:
        current_version = _tag_version_for_hold(tag)
        above = current_version is not None and not version_satisfies_ceiling(
            current_version, rule.max_version
        )
        latest_held = latest is not None and not _target_within_hold(ws, image, latest)
        if above or latest_held:
            clamp_target = _resolve_hold_tag_target(tag, available, rule)
            if clamp_target is not None:
                return clamp_target, None
            if latest_held:
                return None, f"held at <={rule.max_version}; newest {latest} is above it"
    if latest is None or not _target_within_hold(ws, image, latest):
        return None, None
    return latest, None


def check_container(ws: Workspace) -> list[Change]:
    """Read-only check: parse image pins and query registries.

    Returns a list of Change objects.  Non-actionable items (SHA-pinned,
    non-semver tags, network errors) use a ``to`` value prefixed with
    ``[report-only]`` so the report layer can distinguish them.

    Registry queries use stdlib urllib.  Credential resolution may spawn
    bounded subprocesses (``docker-credential-*``, ``aws ecr get-login-password``)
    when helpers are configured; see ``_resolve_auth_for_host``.

    Tags advance across majors; ``image:tag@sha256:...`` pins get their digest
    refreshed when the tag's manifest changed.
    """
    changes: list[Change] = []
    # (image, tag, sha) dedup — sha must be part of the key so multi-stage
    # files that pin the same image:tag at different digests get each
    # occurrence checked independently (one stage can be current while
    # another has drifted).
    seen: set[tuple[str, str | None, str | None]] = set()
    # Registry digest lookups are still deduped per (image, tag): every
    # occurrence resolves to the same upstream digest.
    digest_cache: dict[tuple[str, str], str | None] = {}

    for cf in find_container_files(ws.path):
        refs = _parse_image_refs(cf)
        for ref in refs:
            if ref["is_stage_ref"]:
                continue
            image: str = ref["image"]
            tag: str | None = ref["tag"]
            sha: str | None = ref["sha"]

            key = (image, tag, sha)
            if key in seen:
                continue
            seen.add(key)

            # SHA-pinned (no tag): report only
            if sha and not tag:
                changes.append(
                    Change(
                        name=f"{image}@{sha[:16]}",
                        from_ver="sha-pinned",
                        to=f"{REPORT_ONLY_PREFIX}sha-pinned; use a tag to enable updates",
                    )
                )
                continue

            if sha and tag:
                # tag+sha pin: advance the tag first, then fall back to a
                # digest refresh of the tag already pinned.  Rewriting the tag
                # without its matching digest would leave a pin that resolves
                # to the old image, so both move together as one change.
                # Rolling tags (v1, ubuntu-24-04) have no newer tag to move to;
                # only their digest is refreshed below.
                rolling = not _is_pinnable_image_tag(tag) and tag not in _NON_SEMVER_TAGS
                target_tag, reason = (
                    (None, None) if rolling else _resolve_tag_target(ws, image, tag)
                )
                if reason is not None:
                    changes.append(
                        Change(
                            name=f"{image}:{tag}",
                            from_ver=tag,
                            to=f"{REPORT_ONLY_PREFIX}{reason}",
                        )
                    )
                    continue
                if target_tag is not None:
                    target_digest = _fetch_manifest_digest(image, target_tag)
                    if target_digest is None:
                        changes.append(
                            Change(
                                name=f"{image}:{tag}",
                                from_ver=tag,
                                to=f"{REPORT_ONLY_PREFIX}digest query failed for {target_tag}",
                            )
                        )
                    else:
                        changes.append(
                            Change(
                                name=f"{image}:{tag}",
                                from_ver=f"{tag}@{sha}",
                                to=f"{target_tag}@{target_digest}",
                            )
                        )
                    continue

                cache_key = (image, tag)
                if cache_key in digest_cache:
                    new_digest = digest_cache[cache_key]
                else:
                    new_digest = _fetch_manifest_digest(image, tag)
                    digest_cache[cache_key] = new_digest
                if new_digest is None:
                    changes.append(
                        Change(
                            name=f"{image}:{tag}",
                            from_ver=sha,
                            to=f"{REPORT_ONLY_PREFIX}digest query failed",
                        )
                    )
                elif new_digest == sha:
                    # Already current; no change needed
                    pass
                else:
                    if not _target_within_hold(ws, image, tag):
                        continue
                    # Digest has changed — actionable update
                    changes.append(
                        Change(
                            name=f"{image}:{tag}",
                            from_ver=sha,
                            to=new_digest,
                        )
                    )
                continue

            if not tag:
                # Implicit "latest" — report only
                changes.append(
                    Change(
                        name=image,
                        from_ver="(no tag)",
                        to=f"{REPORT_ONLY_PREFIX}no explicit tag; pin to a semver tag",
                    )
                )
                continue

            target_tag, reason = _resolve_tag_target(ws, image, tag)
            if reason is not None:
                changes.append(
                    Change(
                        name=f"{image}:{tag}",
                        from_ver=tag,
                        to=f"{REPORT_ONLY_PREFIX}{reason}",
                    )
                )
                continue
            if target_tag is not None:
                changes.append(Change(name=f"{image}:{tag}", from_ver=tag, to=target_tag))

    return changes


# ---------------------------------------------------------------------------
# Apply
# ---------------------------------------------------------------------------


_IMAGE_NAME_CHARS = "._-/"


def _ref_match_index(line: str, ref: str) -> int:
    """Return the index of *ref* in *line* at an image-name boundary, or -1.

    Both edges must be boundaries: the character before must not continue an
    image name (so ``nginx`` never matches inside ``my-nginx`` or
    ``docker.io/library/nginx``) and the character after must not continue a
    tag (so ``image:1`` never matches ``image:1.5``).
    """
    start = 0
    while True:
        idx = line.find(ref, start)
        if idx == -1:
            return -1
        end = idx + len(ref)
        left_ok = idx == 0 or not (line[idx - 1].isalnum() or line[idx - 1] in _IMAGE_NAME_CHARS)
        right_ok = end == len(line) or not (line[end].isalnum() or line[end] in "._-")
        if left_ok and right_ok:
            return idx
        start = idx + 1


def _replace_tag_in_line(line: str, image: str, old_tag: str, new_tag: str) -> str:
    """Byte-preserving single-line tag replacement.

    Replaces only the first boundary-correct occurrence of ``<image>:<old_tag>``
    with ``<image>:<new_tag>`` in *line*.  Never reflows or reformats the line.
    """
    old = f"{image}:{old_tag}"
    idx = _ref_match_index(line, old)
    if idx == -1:
        return line
    return line[:idx] + f"{image}:{new_tag}" + line[idx + len(old) :]


def _replace_image_ref_in_line(
    line: str,
    image: str,
    old_tag: str,
    old_sha: str,
    new_tag: str,
    new_sha: str,
) -> str:
    """Replace a held ``<image>:<tag>@<sha>`` reference in one line."""
    old = f"{image}:{old_tag}@{old_sha}"
    idx = _ref_match_index(line, old)
    if idx == -1:
        return line
    return line[:idx] + f"{image}:{new_tag}@{new_sha}" + line[idx + len(old) :]


def _enforce_version_ceilings(
    ws: Workspace, refs: list[dict[str, Any]]
) -> dict[int, tuple[str, str, str | None, str, str | None]]:
    """Return line replacements that clamp held container image refs."""
    line_bumps: dict[int, tuple[str, str, str | None, str, str | None]] = {}
    for ref in refs:
        image: str = ref["image"]
        current_tag: str | None = ref["tag"]
        current_sha: str | None = ref["sha"]
        line_no: int = ref["line_no"]
        if not current_tag or _tag_version_for_hold(current_tag) is None:
            continue

        rule = _resolve_container_hold(ws, image)
        if rule is None:
            continue
        current_version = _tag_version_for_hold(current_tag)
        if current_version is None or version_satisfies_ceiling(current_version, rule.max_version):
            continue

        tags = _fetch_tags(image)
        if tags is None:
            raise clamp_failed(
                image, rule.max_version, "container", "tag fetch failed while resolving image pin"
            )
        target_tag = _resolve_hold_tag_target(current_tag, tags, rule)
        if target_tag is None:
            raise clamp_failed(
                image, rule.max_version, "container", "no available tag satisfies ceiling"
            )

        target_sha: str | None = None
        if current_sha is not None:
            target_sha = _fetch_manifest_digest(image, target_tag)
            if target_sha is None:
                raise clamp_failed(
                    image, rule.max_version, "container", "digest query failed for held tag"
                )
        line_bumps[line_no] = (
            image,
            current_tag,
            current_sha,
            target_tag,
            target_sha,
        )
    return line_bumps


def _apply_helm_values(
    ws: Workspace,
    path: Path,
    tag_bumps: list[tuple[str, str, str]],
    sha_bumps: list[tuple[str, str, str, str]],
    ref_bumps: list[tuple[str, str, str, str, str]],
) -> None:
    """Rewrite tag/digest scalars of Helm image blocks, keeping comments and quoting."""
    import io

    from repo_ops_core.filesystem import round_trip_yaml

    doc = _load_helm_values(path)
    blocks = _helm_image_blocks(doc)
    nodes = {int(ref["line_no"]): node for node, ref in blocks}
    holds = _enforce_version_ceilings(ws, [ref for _, ref in blocks])
    changed = False

    def put(node: Any, key: str, value: str) -> None:
        nonlocal changed
        old = node[key]
        if old != value:
            node[key] = type(old)(value)
            changed = True

    for line_no, (_image, _old_tag, old_sha, new_tag, new_sha) in holds.items():
        put(nodes[line_no], "tag", new_tag)
        if old_sha is not None and new_sha is not None:
            put(nodes[line_no], "digest", new_sha)
    for node, ref in blocks:
        key = (ref["image"], ref["tag"], ref["sha"])
        for image, old_tag, new_tag in tag_bumps:
            if key == (image, old_tag, None):
                put(node, "tag", new_tag)
        for image, old_tag, old_sha, new_tag, new_sha in ref_bumps:
            if key == (image, old_tag, old_sha):
                put(node, "tag", new_tag)
                put(node, "digest", new_sha)
        for image, tag, old_sha, new_sha in sha_bumps:
            if key == (image, tag, old_sha):
                put(node, "digest", new_sha)
    if changed:
        buf = io.StringIO()
        round_trip_yaml().dump(doc, buf)
        guarded_write(path, buf.getvalue().encode("utf-8"), ws.git_repo, appender="container")


def apply_container(ws: Workspace) -> None:
    """Apply image tag bumps and digest refreshes in-place (byte-preserving single-line edits).

    Reuses ``check_container`` for discovery so plan and apply share one
    resolution path, then rewrites only the tag or digest portion of each
    matched line. Verify digest-checks those rewritten refs (no pull/build).

    SHA-pinned images without a tag are skipped unconditionally (report-only
    by design).
    """
    # Reuse check_container so tag/digest resolution cannot drift from plan.
    tag_bumps: list[tuple[str, str, str]] = []
    sha_bumps: list[tuple[str, str, str, str]] = []
    # tag+digest pins moving to a new tag: both halves rewritten together.
    ref_bumps: list[tuple[str, str, str, str, str]] = []
    for ch in check_container(ws):
        if ch.to.startswith(REPORT_ONLY_PREFIX):
            continue
        image, tag = ch.name.rsplit(":", 1)
        if ch.from_ver.startswith("sha256:"):
            sha_bumps.append((image, tag, ch.from_ver, ch.to))
        elif "@" in ch.from_ver:
            old_tag, old_sha = ch.from_ver.split("@", 1)
            new_tag, new_sha = ch.to.split("@", 1)
            ref_bumps.append((image, old_tag, old_sha, new_tag, new_sha))
        else:
            tag_bumps.append((image, ch.from_ver, ch.to))

    for cf in find_container_files(ws.path):
        if (
            _is_helm_values_name(cf.name)
            and not _is_compose_name(cf.name)
            and not _is_workflow_path(cf)
        ):
            _apply_helm_values(ws, cf, tag_bumps, sha_bumps, ref_bumps)
            continue
        # Apply bumps in-place (byte-preserving, CRLF-safe). newline="" keeps the
        # file's own line endings on read; the write puts the same bytes back.
        with cf.open("r", encoding="utf-8", errors="surrogateescape", newline="") as fh:
            original = fh.read()
        lines = original.splitlines(keepends=True)
        changed = False
        refs = _parse_image_refs(cf)
        # Only the pin positions this parse reported are rewritten: a bare
        # image:tag substring elsewhere in the file (labels, echo, comments)
        # is not a pin.
        pin_lines: dict[tuple[str, str | None, str | None], set[int]] = {}
        for ref in refs:
            if ref["is_stage_ref"]:
                continue
            key = (str(ref["image"]), ref["tag"], ref["sha"])
            pin_lines.setdefault(key, set()).add(int(ref["line_no"]))
        hold_bumps = _enforce_version_ceilings(ws, refs)

        for line_no, (image, old_tag, old_sha, new_tag, new_sha) in hold_bumps.items():
            i = line_no - 1
            if not 0 <= i < len(lines):
                continue
            if old_sha is None:
                updated = _replace_tag_in_line(lines[i], image, old_tag, new_tag)
            elif new_sha is not None:
                updated = _replace_image_ref_in_line(
                    lines[i], image, old_tag, old_sha, new_tag, new_sha
                )
            else:
                continue
            if updated != lines[i]:
                lines[i] = updated
                changed = True

        # Patch every line carrying the outdated ref, not just the first:
        # multi-stage files legitimately pin the same base image at more
        # than one FROM line, and each occurrence must be updated.
        for image, old_tag, new_tag in tag_bumps:
            for i in sorted(pin_lines.get((image, old_tag, None), ())):
                i -= 1
                if not 0 <= i < len(lines):
                    continue
                updated = _replace_tag_in_line(lines[i], image, old_tag, new_tag)
                if updated != lines[i]:
                    lines[i] = updated
                    changed = True

        for image, old_tag, old_sha, new_tag, new_sha in ref_bumps:
            for i in sorted(pin_lines.get((image, old_tag, old_sha), ())):
                i -= 1
                if not 0 <= i < len(lines):
                    continue
                updated = _replace_image_ref_in_line(
                    lines[i], image, old_tag, old_sha, new_tag, new_sha
                )
                if updated != lines[i]:
                    lines[i] = updated
                    changed = True

        for image, tag, old_sha, new_sha in sha_bumps:
            for i in sorted(pin_lines.get((image, tag, old_sha), ())):
                i -= 1
                if not 0 <= i < len(lines):
                    continue
                updated = _replace_image_ref_in_line(lines[i], image, tag, old_sha, tag, new_sha)
                if updated != lines[i]:
                    lines[i] = updated
                    changed = True

        if changed:
            guarded_write(
                cf,
                "".join(lines).encode("utf-8", errors="surrogateescape"),
                ws.git_repo,
                appender="container",
            )


def _format_image_ref(image: str, tag: str | None, sha: str | None) -> str:
    out = image
    if tag:
        out = f"{out}:{tag}"
    if sha:
        out = f"{out}@{sha}"
    return out


def _refs_on_changed_lines(
    before: bytes | None,
    after: bytes,
    *,
    compose: bool,
    helm: bool = False,
    workflow: bool = False,
) -> list[dict[str, Any]]:
    """Image refs on lines the apply rewrite changed (or every ref in a new file)."""
    after_text = after.decode("utf-8", errors="replace")
    if workflow:
        parsed = _parse_workflow_images(after_text)
    elif helm:
        from repo_ops_core.filesystem import round_trip_yaml

        def image_refs(text: str) -> dict[tuple[Any, ...], dict[str, Any]]:
            doc = round_trip_yaml().load(text)
            paths: dict[int, tuple[Any, ...]] = {}

            def walk(node: Any, path: tuple[Any, ...]) -> None:
                paths[id(node)] = path
                if isinstance(node, dict):
                    for key, value in node.items():
                        walk(value, (*path, key))
                elif isinstance(node, list):
                    for index, value in enumerate(node):
                        walk(value, (*path, index))

            walk(doc, ())
            return {paths[id(node)]: ref for node, ref in _helm_image_blocks(doc)}

        after_refs = image_refs(after_text)
        if before is None:
            return list(after_refs.values())
        before_refs = image_refs(before.decode("utf-8", errors="replace"))
        return [
            ref
            for path, ref in after_refs.items()
            if path not in before_refs
            or any(before_refs[path][key] != ref[key] for key in ("image", "tag", "sha"))
        ]
    elif compose:
        parsed = _parse_compose_images(after_text)
    else:
        parsed = _parse_from_lines(after_text)
    by_line = {int(ref["line_no"]): ref for ref in parsed}
    after_lines = after_text.splitlines()
    if before is None:
        return [ref for ref in parsed if not ref["is_stage_ref"]]
    before_lines = before.decode("utf-8", errors="replace").splitlines()
    n = max(len(before_lines), len(after_lines))
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str | None, str | None]] = set()
    for i in range(n):
        old = before_lines[i] if i < len(before_lines) else None
        new = after_lines[i] if i < len(after_lines) else None
        if old == new:
            continue
        ref = by_line.get(i + 1)
        if ref is None or ref["is_stage_ref"]:
            continue
        key = (str(ref["image"]), ref["tag"], ref["sha"])
        if key in seen:
            continue
        seen.add(key)
        out.append(ref)
    return out


def _head_bytes(repo: Path, rel: str) -> bytes | None:
    proc = subprocess.run(
        ["git", "-C", str(repo), "show", f"HEAD:{rel}"], capture_output=True, timeout=60
    )
    return proc.stdout if proc.returncode == 0 else None


def verify_container(owned_edits: dict[str, OwnedEdit], repo: Path | None = None) -> str | None:
    """Digest-check image refs rewritten by this apply. None means verified.

    Only ``FROM`` / compose ``image:`` refs on lines in *owned_edits* are
    resolved (HEAD then GET, anonymous token when challenged). Unchanged
    pins in the same file are not queried. A ref that does not resolve
    fails with the ref and the registry or network error named. An edit to a
    file that was clean records no before bytes (they are HEAD's), so *repo*
    is read for them; without it every ref in such a file is checked.
    """
    for rel, edit in owned_edits.items():
        if edit.applied is None:
            continue
        before = edit.before
        if before is None and edit.from_head and repo is not None:
            before = _head_bytes(repo, rel)
        name = Path(rel).name
        compose = _is_compose_name(name)
        workflow = _is_workflow_path(Path(rel))
        helm = _is_helm_values_name(name) and not compose and not workflow
        if not (workflow or helm or compose or _DOCKERFILE_RE.match(name)):
            continue
        for ref in _refs_on_changed_lines(
            before, edit.applied, compose=compose, helm=helm, workflow=workflow
        ):
            image = str(ref["image"])
            tag = ref["tag"]
            sha = ref["sha"]
            manifest_ref = tag or sha or "latest"
            _digest, err = _resolve_manifest_digest(image, str(manifest_ref))
            if err:
                return f"{_format_image_ref(image, tag, sha)}: {err}"
    return None


# ---------------------------------------------------------------------------
# Public API. Underscored helpers remain importable for unit tests.
# ---------------------------------------------------------------------------

__all__ = [
    "apply_container",
    "check_container",
    "find_container_files",
    "is_container_workspace",
]
