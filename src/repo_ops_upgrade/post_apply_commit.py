"""Post-apply git commits: one conventional commit per verified repo."""

from __future__ import annotations

import hashlib
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from repo_ops_core.config import load_repo_config
from repo_ops_core.filesystem import is_workspace_member
from repo_ops_core.git import run_git
from repo_ops_core.text import first_error_line
from repo_ops_js.workspaces import yarn_workspace_members
from repo_ops_lockfiles.constants import (
    DENO_LOCKFILES,
    GO_LOCKFILES,
    NODE_LOCKFILES,
    PY_LOCKFILES,
    RUST_LOCKFILES,
)
from repo_ops_lockfiles.constants import (
    manifest_names_for_manager as _manifest_names_for_manager,
)
from repo_ops_models import RepoBundle
from repo_ops_upgrade import inflight
from repo_ops_upgrade.submodules import SubmoduleLink

_FORBIDDEN_BASENAMES = frozenset(
    {
        ".env",
        "credentials.json",
        "secrets.json",
        "id_rsa",
        "id_ed25519",
        ".netrc",
        ".npmrc",
        ".yarnrc",
        ".yarnrc.yml",
        ".yarnrc.yaml",
        ".pnpmrc",
        ".pypirc",
        ".git-credentials",
        "credentials",
    }
)
_FORBIDDEN_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".p8")
_FORBIDDEN_FRAGMENTS = (
    "/.env.",
    "/.env/",
    "/secrets/",
    "/credentials/",
    "/.aws/",
    "/.docker/",
    "service-account",
    "private_key",
    "npmauthtoken",
)


@dataclass
class CommitPlan:
    git_repo: Path
    label: str
    message: str
    files: list[str] = field(default_factory=list)
    skipped_reason: str | None = None
    # The skip leaves upgrades unverified and uncommitted: report it as a failure.
    failed: bool = False
    # Content of each file when planned, so a retried commit can refuse a file
    # someone has changed since.
    hashes: dict[str, str] = field(default_factory=dict)


@dataclass
class CommitOutcome:
    git_repo: Path
    label: str
    status: Literal["committed", "skipped", "failed"]
    message: str | None = None
    files: list[str] = field(default_factory=list)
    detail: str | None = None
    hashes: dict[str, str] = field(default_factory=dict)


def is_forbidden_commit_path(path: str) -> bool:
    """True when path must never be staged for an automated deps commit."""
    norm = path.replace("\\", "/").strip()
    candidate = Path(norm)
    if not norm or candidate.is_absolute() or ".." in candidate.parts:
        return True
    base = candidate.name
    lower_base = base.lower()
    if lower_base in _FORBIDDEN_BASENAMES or base in _FORBIDDEN_BASENAMES:
        return True
    if lower_base.startswith(".env"):
        return True
    if any(lower_base.endswith(s) for s in _FORBIDDEN_SUFFIXES):
        return True
    lower_norm = "/" + norm.lower().lstrip("/")
    return any(frag in lower_norm for frag in _FORBIDDEN_FRAGMENTS)


def _lockfile_names_for_manager(manager: str) -> frozenset[str]:
    if manager in ("yarn", "npm", "pnpm", "bun"):
        return frozenset(NODE_LOCKFILES)
    if manager in ("uv", "hatch", "pip-tools", "poetry", "pdm", "pipenv"):
        return frozenset(PY_LOCKFILES)
    if manager == "go":
        return frozenset(GO_LOCKFILES)
    if manager == "rust":
        return frozenset(RUST_LOCKFILES)
    if manager == "deno":
        return frozenset(DENO_LOCKFILES)
    return frozenset()


def upgrade_scoped_paths(
    bundle: RepoBundle,
    porcelain: list[str],
    *,
    extra_gitlink_paths: set[str] | None = None,
) -> list[str]:
    """Porcelain paths that belong to this upgrade (not unrelated dirty files).

    Only paths this run actually modified are included:
    - Exact repo-relative paths from each workspace's ``owned_edits`` (what apply
      recorded it wrote). When those are present, basename and directory-prefix
      matching are not used for that workspace, so a nested dirty file or a
      sibling lockfile (e.g. a pre-existing ``yarn.lock`` on an npm apply) is
      never staged.
    - Root-workspace lockfiles/manifests matched by basename when that workspace
      has no ``owned_edits`` (tests and callers that only set ``changes``).
    - Subdirectory workspaces without ``owned_edits`` contribute no prefix
      match (fail closed): only exact owned paths, remediations, container
      files, SOUP, actions, and declared member ``package.json`` files.
    - Workflow files explicitly bumped by an actions run (exact path match).
    - When the bundle has actions bumps but no workspaces, only the bumped workflow
      file(s) are staged — pre-existing dirty files are never swept in.
    - Submodule gitlink paths explicitly advanced by apply_submodule_tag_advances
      (passed via ``extra_gitlink_paths``) so pointer bumps are committed alongside
      dependency updates rather than left staged-but-uncommitted.
    - Nested package.json files belonging to a declared yarn/npm/pnpm/bun
      workspace member, when the *scanned* workspace is the monorepo root
      (``rel == "."``) — a root-scoped install/upgrade can resolve a
      peer/group-constrained bump into a member's manifest as a side effect,
      and that manifest carries a directory component the basename-only
      root match excludes. Scoped to the root workspace's own declared
      ``workspaces`` globs so unrelated dirty manifests are never swept in.

    - Dockerfile/compose files a container workspace repinned, taken from the
      container module's own discovery. They have no fixed basename set, so
      neither the root-basename nor the subdirectory-prefix match sees them and
      a digest bump would otherwise be applied but left uncommitted.
    - Files an applied remediation hook declares it touched (its own ``files``
      callback, e.g. ``biome_schema`` rewriting ``biome.json``'s schema URL),
      matched by exact repo-relative path. A remediation writes files outside
      the manager's own manifest/lockfile, so neither the root-basename match
      nor the subdirectory-prefix match sees them when the *scanned* workspace
      is the monorepo root. Sourced from the hook's own declaration rather than
      hand-enumerated per manager, so it also covers future remediations that
      write a root-level file.
    - The configured ``[soup].path`` table this apply rewrote, matched by exact
      repo-relative path the same way as remediation files.
    - Files ``[generate].run`` rewrote. Those writes are recorded as
      ``owned_edits`` (they are not a manager lockfile), so they stage with
      the deps commit the same way as the SOUP table.
    """
    # root_wanted: basenames valid at the repo root (no subdirectory prefix).
    root_wanted: set[str] = set()
    # action_paths: exact relative paths of bumped workflow files.
    action_paths: set[str] = set()
    # node_workspace_roots: (root path, member glob patterns) for root-scanned
    # node workspaces monorepos, used to match nested member package.json files.
    node_workspace_roots: list[tuple[Path, set[str]]] = []
    # remediation_paths: exact repo-relative paths an applied remediation hook
    # declared it wrote via its own `files` callback.
    remediation_paths: set[str] = set()
    # container_paths: exact repo-relative paths of the Dockerfile/compose files
    # a container workspace pins images in. They have no fixed basename set to
    # match on, and a compose ``build:`` key can reference a Dockerfile outside
    # the workspace directory, so the container module's own discovery is the
    # only thing that knows the full set.
    container_paths: set[str] = set()
    # soup_paths: exact repo-relative path of the configured SOUP table.
    soup_paths: set[str] = set()
    # owned_paths: exact repo-relative paths record_owned_edits captured.
    owned_paths: set[str] = set()
    # adopted_paths: paths already dirty at run-start that are only this
    # workspace's manifests/lockfiles (a killed run's leftovers). They are
    # upgraded over and committed, so they are neither skipped nor treated as
    # the operator's edits.
    adopted_paths = _bundle_adopted_paths(bundle)

    for wr in bundle.workspaces:
        owned_paths.update(p.replace("\\", "/") for p in wr.owned_edits)
        if not (wr.changes or wr.remediations or wr.owned_edits):
            continue
        if wr.verify_skipped and not wr.owned_edits:
            # Apply wrote nothing and nothing was verified: no commit of its own.
            continue
        try:
            rel = wr.workspace.path.resolve().relative_to(bundle.git_repo.resolve())
        except ValueError:
            rel = Path(".")
        # A root bun/yarn/npm/pnpm apply can rewrite a member package.json as a
        # side effect of the lockfile bump without recording that path in
        # owned_edits. Register declared members before the owned_edits skip so
        # those nested manifests still commit with the lockfile.
        if rel == Path(".") and wr.workspace.manager in ("yarn", "npm", "pnpm", "bun"):
            members = yarn_workspace_members(wr.workspace.path)
            if members:
                node_workspace_roots.append((wr.workspace.path.resolve(), members))
        if wr.owned_edits:
            # Exact owned paths already recorded; do not also match every
            # lockfile basename or every file under a nested prefix.
            continue
        if rel == Path("."):
            # Root workspace: scope by basename only; also include the manifest
            # so a root bump never commits the lockfile while dropping the manifest
            # (partial commit).
            root_wanted.update(_lockfile_names_for_manager(wr.workspace.manager))
            root_wanted.update(_manifest_names_for_manager(wr.workspace.manager))
        if wr.workspace.manager == "container":
            from repo_ops_container.container import find_container_files

            for cf in find_container_files(wr.workspace.path):
                # Both the discovered name and what it resolves to: a repo may
                # ship `Dockerfile` as a symlink to `Containerfile`, and a write
                # through the link is what git reports as modified.
                for candidate in (cf, cf.resolve()):
                    try:
                        cf_rel = candidate.relative_to(bundle.git_repo.resolve())
                    except ValueError:
                        continue
                    container_paths.add(str(cf_rel).replace("\\", "/"))
        for entry in wr.remediations:
            if entry.get("status") != "applied":
                continue
            for f in entry.get("files") or []:
                try:
                    rem_rel = (
                        (wr.workspace.path / f).resolve().relative_to(bundle.git_repo.resolve())
                    )
                except ValueError:
                    continue
                remediation_paths.add(str(rem_rel).replace("\\", "/"))

    if any(wr.changes or wr.remediations for wr in bundle.workspaces):
        soup = load_repo_config(bundle.git_repo).get("soup")
        soup_rel = soup.get("path") if isinstance(soup, dict) else None
        if isinstance(soup_rel, str) and soup_rel.strip():
            soup_paths.add(soup_rel.replace("\\", "/"))

    for ab in bundle.actions:
        if ab.workflow and ab.status == "ok" and ab.pin != ab.latest:
            # Stage only workflow files whose pins were actually changed this run.
            # Report-only, policy-fail, or already-current bumps (pin == latest)
            # must not cause a pre-dirty workflow to be staged.
            action_paths.add(ab.workflow.replace("\\", "/"))

    scoped: list[str] = []
    for path in porcelain:
        norm = path.replace("\\", "/")
        base = Path(norm).name
        if norm in owned_paths:
            scoped.append(path)
            continue
        # A dirty manifest/lockfile left by an earlier killed run of this same
        # upgrade: already the operator's-free dirt, so it commits with the bump.
        if norm in adopted_paths:
            scoped.append(path)
            continue
        # Root-workspace lockfile/manifest: no directory component expected.
        if base in root_wanted and "/" not in norm:
            scoped.append(path)
            continue
        # Exact bumped workflow file.
        if norm in action_paths:
            scoped.append(path)
            continue
        # Submodule gitlink paths advanced by apply_submodule_tag_advances.
        if extra_gitlink_paths and norm in extra_gitlink_paths:
            scoped.append(path)
            continue
        # File an applied remediation hook declared it touched.
        if norm in remediation_paths:
            scoped.append(path)
            continue
        # Configured SOUP table rewritten by this apply.
        if norm in soup_paths:
            scoped.append(path)
            continue
        # Dockerfile/compose file a container workspace repinned.
        if norm in container_paths:
            scoped.append(path)
            continue
        # Nested workspace-member package.json touched by a root-scanned node
        # workspaces monorepo apply (e.g. yarn resolving a peer/group-constrained
        # bump into a member package).
        if base == "package.json" and node_workspace_roots:
            member_dir = (bundle.git_repo / norm).resolve().parent
            for root_path, members in node_workspace_roots:
                if is_workspace_member(member_dir, root_path, members):
                    scoped.append(path)
                    break
    return scoped


def _parse_porcelain(stdout: str) -> list[str]:
    """Extract changed paths from ``git status --porcelain -z`` output.

    With ``-z`` each record is NUL-terminated and paths are emitted verbatim
    (no quoting/escaping), so no unquoting step is needed. A rename/copy
    record (status code ``R`` or ``C`` in either column) is followed by a
    second, separate NUL-terminated field carrying the origin path — that
    field is consumed but discarded so only the new path is returned.
    """
    fields = stdout.split("\0")
    if fields and fields[-1] == "":
        fields.pop()
    paths: list[str] = []
    i = 0
    while i < len(fields):
        entry = fields[i]
        i += 1
        if len(entry) < 4:
            continue
        code = entry[:2]
        path = entry[3:]
        if "R" in code or "C" in code:
            i += 1  # origin path field; consumed but discarded
        if path:
            paths.append(path)
    return paths


def porcelain_changed_paths(repo: Path) -> list[str]:
    proc = run_git(repo, "status", "--porcelain", "-z", timeout=60)
    if proc.returncode != 0:
        return []
    return _parse_porcelain(proc.stdout)


def content_hash(repo: Path, rel: str) -> str:
    """What a commit of *rel* would record: file bytes, a gitlink's HEAD, or absence."""
    p = repo / rel
    if p.is_dir():
        return "gitlink:" + run_git(p, "rev-parse", "HEAD", timeout=30).stdout.strip()
    if not p.is_file():
        return "absent"
    with p.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def filter_safe_paths(paths: list[str]) -> tuple[list[str], list[str]]:
    safe: list[str] = []
    blocked: list[str] = []
    for p in paths:
        if is_forbidden_commit_path(p):
            blocked.append(p)
        else:
            safe.append(p)
    return safe, blocked


def _bundle_started_dirty(bundle: RepoBundle) -> bool:
    return any(wr.started_dirty for wr in bundle.workspaces)


def _bundle_adopted_paths(bundle: RepoBundle) -> set[str]:
    """Dirty-at-run-start paths that are only this run's manifests/lockfiles."""
    return {p.replace("\\", "/") for wr in bundle.workspaces for p in wr.adopted_dirty}


def _bundle_apply_ok(bundle: RepoBundle) -> tuple[bool, str | None]:
    if not bundle.workspaces:
        # Actions-only repo (workflows but no package manifest): still committable
        # when an action bump was actually applied. The porcelain check downstream
        # is the real arbiter, so a report-only bump (pin == latest) still skips as
        # "no changes to commit".
        if any(ab.status == "ok" and ab.pin != ab.latest for ab in bundle.actions):
            return True, None
        return False, "no workspaces"
    for wr in bundle.workspaces:
        # A workspace skipped as dirty must NOT veto the whole repo — a clean
        # sibling's bump still commits. The dirty workspace contributes no
        # wr.changes, so upgrade_scoped_paths excludes it and its dirty files are
        # never staged; if every workspace was skipped, scoping yields nothing and
        # the commit skips as "no upgrade-scoped changes".
        if wr.status == "fail":
            if wr.verify_error:
                return False, f"verify failed: {first_error_line(wr.verify_error)}"
            return False, first_error_line(wr.error) or "apply failed"
    if any(ab.status == "fail" for ab in bundle.actions):
        return False, "action failures"
    if bundle.any_fail():
        return False, "workspace failures"
    return True, None


def _has_actionable_repo_changes(bundle: RepoBundle) -> bool:
    for wr in bundle.workspaces:
        if wr.changes or wr.remediations:
            return True
    for ab in bundle.actions:
        if ab.status == "ok" and ab.pin != ab.latest:
            return True
    return bool(porcelain_changed_paths(bundle.git_repo))


_ACTIONS_SUBJECT = "chore(ci): bump GitHub Actions pins"


def _is_container_basename(name: str) -> bool:
    """True when *name* is a Dockerfile/Containerfile/compose basename."""
    if name in {
        "dockerfile",
        "containerfile",
        "docker-compose.yml",
        "docker-compose.yaml",
        "compose.yml",
        "compose.yaml",
    }:
        return True
    if name.startswith("dockerfile.") or name.startswith("containerfile."):
        return True
    return name.endswith((".containerfile", ".compose.yml", ".compose.yaml"))


def classify_commit_subject(files: list[str]) -> str:
    """One-line Conventional Commits subject from changed paths.

    Enumerates ALL matched ecosystems so mixed commits are not misattributed to
    whichever ecosystem happened to be checked first (e.g. a yarn.lock + workflow
    commit must not become "chore(ci): bump GitHub Actions pins").
    Single-ecosystem commits keep the same subjects as before so existing callers
    are unaffected. Mixed commits produce a compound subject with scope "deps,ci"
    or "deps" as appropriate.
    """
    names = {Path(p).name.lower() for p in files}
    has_ci = any(n.endswith(".yml") or n.endswith(".yaml") for n in names) and any(
        ".github" in p.replace("\\", "/") for p in files
    )
    has_go = any(n in ("go.mod", "go.sum") for n in names)
    has_rust = any(n == "cargo.lock" or (n.endswith(".toml") and "cargo" in n) for n in names)
    has_python = any(
        n
        in (
            "pyproject.toml",
            "uv.lock",
            "poetry.lock",
            "pdm.lock",
            "pipfile.lock",
            "requirements.txt",
            "requirements.in",
        )
        for n in names
    )
    has_deno = any(n in ("deno.lock", "deno.json", "deno.jsonc") for n in names)
    has_nuget = any(
        n in ("packages.lock.json", "global.json")
        or n.endswith((".csproj", ".fsproj", ".vbproj", ".props", ".targets"))
        for n in names
    )
    has_node = any(
        n
        in (
            "package.json",
            "package-lock.json",
            "pnpm-lock.yaml",
            "pnpm-workspace.yaml",
            "yarn.lock",
            "bun.lock",
            "bun.lockb",
        )
        for n in names
    )
    has_container = any(_is_container_basename(n) for n in names)
    has_hooks = any(n in (".pre-commit-config.yaml", ".pre-commit-config.yml") for n in names)

    dep_parts: list[str] = []
    if has_go:
        dep_parts.append("Go modules")
    if has_rust:
        dep_parts.append("Rust lockfiles")
    if has_python:
        dep_parts.append("Python dependencies")
    if has_node:
        dep_parts.append("Node lockfiles and manifests")
    if has_deno:
        dep_parts.append("Deno lockfiles")
    if has_nuget:
        dep_parts.append("NuGet packages")
    if has_container:
        dep_parts.append("container image pins")

    has_deps = bool(dep_parts)

    if not has_deps and not has_ci and not has_hooks:
        return "chore(deps): apply repo-ops dependency updates"
    if has_hooks and not has_deps and not has_ci:
        return "chore(hooks): bump pre-commit hook pins"
    if has_ci and not has_deps and not has_hooks:
        # Actions-only: keep the original single-ecosystem subject.
        return _ACTIONS_SUBJECT
    if has_ci and has_hooks and not has_deps:
        return "chore(hooks,ci): bump pre-commit hook pins and CI pins"
    if has_deps and not has_ci and not has_hooks:
        if len(dep_parts) == 1:
            # Single ecosystem: keep the original subject wording.
            labels = {
                "Go modules": "chore(deps): update Go modules",
                "Rust lockfiles": "chore(deps): update Rust lockfiles",
                "Python dependencies": "chore(deps): update Python dependencies",
                "Node lockfiles and manifests": (
                    "chore(deps): update Node lockfiles and manifests"
                ),
                "Deno lockfiles": "chore(deps): update Deno lockfiles",
                "NuGet packages": "chore(deps): update NuGet packages",
                "container image pins": "chore(deps): update container image pins",
            }
            return labels[dep_parts[0]]
        # Multiple dep ecosystems, no CI: "deps" scope, enumerate them.
        parts_str = ", ".join(dep_parts[:-1]) + ", and " + dep_parts[-1]
        return f"chore(deps): update {parts_str}"
    if len(dep_parts) == 1:
        parts_str = dep_parts[0]
    else:
        parts_str = ", ".join(dep_parts[:-1]) + ", and " + dep_parts[-1]
    extras: list[str] = []
    scopes = ["deps"]
    if has_hooks:
        extras.append("hook pins")
        scopes.append("hooks")
    if has_ci:
        extras.append("CI pins")
        scopes.append("ci")
    extra_str = " and " + " and ".join(extras)
    return f"chore({','.join(scopes)}): update {parts_str}{extra_str}"


def _workflow_runtime_bumps(bundle: RepoBundle) -> list[tuple[str, str | None]]:
    """Runtime workflow inputs this apply moved, as ``(runtime, new version)``.

    The paths alone cannot tell a ``bun-version:`` bump from a ``uses:`` bump:
    both touch one workflow file, so only the recorded change rows name the
    runtime.
    """
    found: dict[str, str | None] = {}
    for wr in bundle.workspaces:
        for change in wr.changes:
            if change.name.endswith("-version") and change.name != "bun-version":
                found[change.name[: -len("-version")]] = change.to
        for entry in wr.remediations:
            if entry.get("id") != "bun_workflow_version" or entry.get("status") != "applied":
                continue
            match = re.search(r"bun-version → (\S+)", str(entry.get("detail") or ""))
            found["bun"] = match.group(1) if match else None
    return sorted(found.items())


def _runtime_subject(runtimes: list[tuple[str, str | None]], *, also_actions: bool) -> str:
    parts = [f"{name} to {version}" if version else name for name, version in runtimes]
    joined = ", ".join(parts[:-1]) + " and " + parts[-1] if len(parts) > 1 else parts[0]
    if also_actions:
        return f"chore(ci): bump GitHub Actions pins and {joined} in workflows"
    return f"chore(ci): bump {joined} in workflows"


def build_conventional_message(bundle: RepoBundle, files: list[str]) -> str:
    subject = classify_commit_subject(files)
    runtimes = _workflow_runtime_bumps(bundle)
    if runtimes and subject == _ACTIONS_SUBJECT:
        actions_moved = any(ab.status == "ok" and ab.pin != ab.latest for ab in bundle.actions)
        subject = _runtime_subject(runtimes, also_actions=actions_moved)
    body_lines = [f"Automated post-apply commit for {bundle.git_repo.name}."]
    if bundle.workspaces:
        changed_ws = [wr for wr in bundle.workspaces if wr.changes]
        if changed_ws:
            body_lines.append("")
            body_lines.append("Workspaces:")
            for wr in changed_ws[:8]:
                ws = wr.workspace
                moved = [
                    f"{c.name} {c.from_ver} → {c.to}"
                    for c in wr.changes
                    if not (c.from_ver == "changed" and c.to == "changed")
                ]
                line = f"- {ws.label} ({ws.ecosystem}/{ws.manager})"
                if moved:
                    line += ": " + ", ".join(moved[:6]) + (", …" if len(moved) > 6 else "")
                body_lines.append(line)
            if len(changed_ws) > 8:
                body_lines.append(f"- … and {len(changed_ws) - 8} more")
    body = "\n".join(body_lines)
    return f"{subject}\n\n{body}"


def _changed_since_apply(bundle: RepoBundle, scoped: list[str]) -> list[str]:
    """Scoped paths whose bytes are no longer what apply wrote (someone edited them since)."""
    applied = {
        rel.replace("\\", "/"): edit.applied
        for wr in bundle.workspaces
        for rel, edit in wr.owned_edits.items()
    }
    out: list[str] = []
    for path in scoped:
        norm = path.replace("\\", "/")
        if norm not in applied:
            continue
        target = bundle.git_repo / norm
        current = target.read_bytes() if target.is_file() else None
        if current != applied[norm]:
            out.append(path)
    return out


def plan_repo_commit(
    bundle: RepoBundle,
    *,
    extra_gitlink_paths: set[str] | None = None,
) -> CommitPlan:
    repo = bundle.git_repo
    ok, reason = _bundle_apply_ok(bundle)
    if not ok:
        return CommitPlan(repo, bundle.label, "", skipped_reason=reason)
    if not _has_actionable_repo_changes(bundle):
        return CommitPlan(repo, bundle.label, "", skipped_reason="no changes to commit")
    files = porcelain_changed_paths(repo)
    if not files:
        return CommitPlan(repo, bundle.label, "", skipped_reason="clean worktree")
    # Always scope to paths this run actually modified so that pre-existing dirty
    # files (e.g. an operator-kept yarn.lock) are never swept into a commit, even
    # when the repo was clean at run-start.
    scoped = upgrade_scoped_paths(bundle, files, extra_gitlink_paths=extra_gitlink_paths)
    if not scoped and _bundle_started_dirty(bundle) and any(wr.changes for wr in bundle.workspaces):
        # The checkout already holds these upgrades (an earlier run's kept edits),
        # so this run wrote nothing it can attribute and verified nothing.
        return CommitPlan(
            repo,
            bundle.label,
            "",
            skipped_reason=(
                "upgrades were already in the dirty worktree (e.g. kept after a failed "
                "verify): not verified, not committed; revert them and rerun, or verify "
                "and commit by hand"
            ),
            failed=True,
        )
    if not scoped:
        skip_reason = (
            "no upgrade-scoped changes to commit (dirty worktree)"
            if _bundle_started_dirty(bundle)
            else "no upgrade-scoped changes to commit"
        )
        return CommitPlan(repo, bundle.label, "", skipped_reason=skip_reason)
    yours = sorted(
        p
        for p in scoped
        if p.replace("\\", "/") in bundle.pre_dirty - _bundle_adopted_paths(bundle)
    )
    if yours:
        # Committing the rest would split a manifest from its lockfile, so the
        # whole update stays in the working tree beside the operator's edits.
        return CommitPlan(
            repo,
            bundle.label,
            "",
            skipped_reason=f"left uncommitted: your edits in {', '.join(yours)}",
        )
    changed = _changed_since_apply(bundle, scoped)
    if changed:
        return CommitPlan(
            repo,
            bundle.label,
            "",
            skipped_reason=f"left uncommitted: changed since apply: {', '.join(changed)}",
        )
    files = scoped
    safe, blocked = filter_safe_paths(files)
    if blocked:
        return CommitPlan(
            repo,
            bundle.label,
            "",
            skipped_reason=f"forbidden paths: {', '.join(blocked[:3])}"
            + ("…" if len(blocked) > 3 else ""),
        )
    if not safe:
        return CommitPlan(repo, bundle.label, "", skipped_reason="no safe paths to stage")
    return CommitPlan(
        repo,
        bundle.label,
        build_conventional_message(bundle, safe),
        files=safe,
        hashes={rel: content_hash(repo, rel) for rel in safe},
    )


def _resync_index_to_head(repo: Path) -> None:
    # A pre-commit hook that rewrites and re-adds files (a version sync, say) does so
    # in the pathspec commit's temporary index, so the real index keeps the pre-hook
    # content and shows them staged back to it. That includes files the hook adds
    # beyond the pathspec, so point every path HEAD just recorded at HEAD again.
    changed = run_git(repo, "diff-tree", "--no-commit-id", "--name-only", "-r", "-z", "HEAD")
    paths = [p for p in changed.stdout.split("\0") if p]
    if paths:
        run_git(repo, "reset", "-q", "--", *paths, timeout=120)


def execute_commit_plan(plan: CommitPlan) -> CommitOutcome:
    # A commit hook that outlasts the git timeout must fail this repo only; an
    # escaping exception aborts every other repo's commit and the report.
    try:
        return _execute_commit_plan(plan)
    except (subprocess.SubprocessError, OSError) as exc:
        return CommitOutcome(plan.git_repo, plan.label, "failed", detail=str(exc))


def _staged_paths(repo: Path) -> set[str]:
    proc = run_git(repo, "diff", "--cached", "--name-only", "-z", timeout=60)
    return set(proc.stdout.split("\0")) - {""} if proc.returncode == 0 else set()


def _unstage_added(plan: CommitPlan, staged_before: set[str]) -> None:
    """Undo this plan's ``git add`` after a failed commit; what was already staged stays."""
    added = [p for p in plan.files if p not in staged_before]
    if added:
        run_git(plan.git_repo, "reset", "-q", "--", *added, timeout=60)


def _execute_commit_plan(plan: CommitPlan) -> CommitOutcome:
    if plan.skipped_reason:
        return CommitOutcome(
            plan.git_repo,
            plan.label,
            "failed" if plan.failed else "skipped",
            detail=plan.skipped_reason,
        )
    staged_before = _staged_paths(plan.git_repo)
    for path in plan.files:
        add = run_git(plan.git_repo, "add", "--", path, timeout=120)
        if add.returncode != 0:
            _unstage_added(plan, staged_before)
            err = (add.stderr or add.stdout or "git add failed").strip()
            return CommitOutcome(
                plan.git_repo,
                plan.label,
                "failed",
                message=plan.message,
                files=plan.files,
                detail=f"git add {path!r}: {err}",
                hashes=plan.hashes,
            )
    # Pathspec-limited: anything someone else already staged stays staged and
    # out of repo-ops' commit.
    # -S signs whatever the repository's own config says, and fails rather than commit unsigned.
    commit = run_git(
        plan.git_repo,
        "commit",
        "-S",
        "-m",
        plan.message,
        "--",
        *plan.files,
        timeout=120,
    )
    if commit.returncode != 0:
        _unstage_added(plan, staged_before)
        err = (commit.stderr or commit.stdout or "git commit failed").strip()
        return CommitOutcome(
            plan.git_repo,
            plan.label,
            "failed",
            message=plan.message,
            files=plan.files,
            detail=err,
            hashes=plan.hashes,
        )
    _resync_index_to_head(plan.git_repo)
    inflight.forget(plan.git_repo, plan.files)
    return CommitOutcome(
        plan.git_repo,
        plan.label,
        "committed",
        message=plan.message,
        files=plan.files,
    )


def run_post_apply_commits(
    bundles: dict[Path, RepoBundle],
    *,
    quiet: bool = False,
    max_workers: int = 8,
    submodule_gitlink_map: dict[Path, set[str]] | None = None,
) -> tuple[list[CommitOutcome], int]:
    """Plan and execute one commit per eligible git repo.

    Bundles are processed in parallel (each is an independent git repo so commits
    do not race). Output ordering is deterministic: outcomes are sorted by label
    before printing, matching the serial behaviour. max_workers caps the thread pool.

    ``submodule_gitlink_map`` maps a parent git_repo path to the set of submodule
    relative paths whose gitlinks were staged by apply_submodule_tag_advances.
    These paths are passed to upgrade_scoped_paths so pointer bumps are committed
    alongside dependency updates rather than left staged-but-uncommitted.
    """
    sorted_bundles = sorted(bundles.values(), key=lambda b: b.label)

    def _process(bundle: RepoBundle) -> CommitOutcome:
        gitlinks = (submodule_gitlink_map or {}).get(bundle.git_repo)
        return execute_commit_plan(plan_repo_commit(bundle, extra_gitlink_paths=gitlinks))

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        # Submit in label order so futures list is already sorted.
        futures = [executor.submit(_process, b) for b in sorted_bundles]
        outcomes = [f.result() for f in futures]

    exit_code = 0
    for outcome in outcomes:
        if outcome.status == "failed":
            exit_code = 1
        if not quiet:
            _print_outcome(outcome)
    return outcomes, exit_code


def _print_outcome(outcome: CommitOutcome) -> None:
    prefix = outcome.label
    if outcome.status == "committed":
        print(f"[commit] {prefix}: committed ({len(outcome.files)} files)")
    elif outcome.status == "skipped":
        print(f"[commit skip] {prefix}: {outcome.detail}")
    elif outcome.status == "failed":
        print(f"[commit fail] {prefix}: {outcome.detail}", file=sys.stderr)


# ---------------------------------------------------------------------------
# Umbrella submodule pointer-bump commits
# ---------------------------------------------------------------------------


def _dirty_gitlink_paths_for_children(
    umbrella: Path,
    submodule_paths: list[str],
    committed_child_repos: set[Path],
    submodule_links: list[SubmoduleLink],
) -> list[str]:
    """Return submodule gitlink paths in *umbrella* that: (a) are dirty and
    (b) correspond to a child repo that received a commit this run.

    Only paths present in *submodule_paths* (derived from SubmoduleLinks whose
    parent == umbrella) that also appear in *committed_child_repos* are
    eligible — unrelated dirty files are never touched.
    """
    # Map submodule path → child git_repo so we can cross-check against
    # committed_child_repos.
    path_to_child: dict[str, Path] = {}
    for link in submodule_links:
        if link.parent.resolve() == umbrella.resolve():
            path_to_child[link.path.replace("\\", "/")] = link.git_repo.resolve()

    # Subset: only submodule paths whose children were committed this run.
    eligible: set[str] = {p for p, child in path_to_child.items() if child in committed_child_repos}
    if not eligible:
        return []

    proc = run_git(umbrella, "status", "--porcelain", "-z", timeout=60)
    if proc.returncode != 0:
        return []

    dirty = {
        norm
        for path in _parse_porcelain(proc.stdout)
        if (norm := path.replace("\\", "/")) in eligible
    }
    return sorted(dirty)


def commit_umbrella_submodule_pointers(
    submodule_links: list[SubmoduleLink],
    child_outcomes: list[CommitOutcome],
    *,
    quiet: bool = False,
) -> tuple[list[CommitOutcome], int]:
    """Commit submodule pointer bumps in umbrella repos after child commits.

    One commit per eligible umbrella repo is produced; each
    stages only the gitlink paths corresponding to children that received a
    commit this run — pre-existing dirty paths are never touched.

    Returns ``(outcomes, exit_code)`` matching ``run_post_apply_commits``.
    """
    if not submodule_links:
        return [], 0

    committed_children: set[Path] = {
        o.git_repo.resolve() for o in child_outcomes if o.status == "committed"
    }
    if not committed_children:
        return [], 0

    # Collect unique umbrella repos.
    umbrella_repos: dict[Path, list[str]] = {}
    for link in submodule_links:
        parent = link.parent.resolve()
        umbrella_repos.setdefault(parent, []).append(link.path.replace("\\", "/"))

    outcomes: list[CommitOutcome] = []
    exit_code = 0

    for umbrella, submodule_paths in sorted(umbrella_repos.items(), key=lambda x: str(x[0])):
        label = umbrella.name

        dirty_paths = _dirty_gitlink_paths_for_children(
            umbrella,
            submodule_paths,
            committed_children,
            submodule_links,
        )
        if not dirty_paths:
            # No gitlinks to bump — skip silently (no output to keep noise down).
            continue

        n = len(dirty_paths)
        child_names = ", ".join(Path(p).name for p in sorted(dirty_paths))
        subject = f"chore(submodules): bump {n} child pin(s)"
        body = f"Automated pointer-bump commit for {label}.\n\nChildren updated: {child_names}"
        message = f"{subject}\n\n{body}"

        # Stage exactly the qualifying gitlink paths.
        add_failed = False
        for p in dirty_paths:
            add = run_git(umbrella, "add", "--", p, timeout=120)
            if add.returncode != 0:
                err = (add.stderr or add.stdout or "git add failed").strip()
                outcome = CommitOutcome(
                    umbrella,
                    label,
                    "failed",
                    detail=f"git add {p!r}: {err}",
                )
                outcomes.append(outcome)
                if not quiet:
                    _print_outcome(outcome)
                exit_code = 1
                add_failed = True
                break
        if add_failed:
            continue

        commit = run_git(umbrella, "commit", "-S", "-m", message, "--", *dirty_paths, timeout=120)
        if commit.returncode != 0:
            err = (commit.stderr or commit.stdout or "git commit failed").strip()
            outcome = CommitOutcome(umbrella, label, "failed", detail=err)
            outcomes.append(outcome)
            if not quiet:
                _print_outcome(outcome)
            exit_code = 1
            continue
        _resync_index_to_head(umbrella)

        outcome = CommitOutcome(
            umbrella,
            label,
            "committed",
            message=message,
            files=dirty_paths,
        )
        outcomes.append(outcome)
        if not quiet:
            _print_outcome(outcome)

    return outcomes, exit_code
