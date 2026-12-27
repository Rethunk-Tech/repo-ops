"""Data classes for upgrade workspaces, results, and GitHub Actions bumps."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from repo_ops_core.tee import redact_secrets

VERIFY_ERROR_MAX = 2048

# Shared marker substring for the dirty-worktree skip error message. Producers
# that set WorkspaceResult.error for a dirty-skip (e.g. repo_ops_upgrade's
# orchestration/report modules) should import and use this constant rather
# than hardcoding the literal, so any_dirty_skip() below stays in sync with
# the exact wording a future change might make.
DIRTY_SKIP_MARKER = "dirty git worktree"
REPORT_ONLY_PREFIX = "[report-only] "


@dataclass
class Change:
    name: str
    from_ver: str
    to: str
    # Monorepo member directory relative to the result's workspace; "" is the workspace itself.
    member: str = ""
    # Date a too-young release comes of age; set only on a behind-latest row held for its age.
    held_until: str = ""

    def to_json(self) -> dict[str, str]:
        out = {"name": self.name, "from": self.from_ver, "to": self.to}
        if self.member:
            out["member"] = self.member
        if self.held_until:
            out["held"] = "min-publish-age"
            out["held_until"] = self.held_until
        return out


@dataclass
class Workspace:
    path: Path
    ecosystem: str
    manager: str
    git_repo: Path
    label: str


@dataclass
class OwnedEdit:
    """One path repo-ops wrote: its bytes before (None = absent), after, and whether
    "before" is simply HEAD's version."""

    before: bytes | None
    from_head: bool
    applied: bytes | None


class WorkspaceSkip(Exception):
    """A checker or applier declines the workspace: it is reported as skipped, not failed."""


@dataclass
class WorkspaceResult:
    workspace: Workspace
    status: str = "ok"
    changes: list[Change] = field(default_factory=list)
    behind_latest: list[Change] = field(default_factory=list)
    overrides_audit: list[dict[str, str]] = field(default_factory=list)
    remediations: list[dict[str, Any]] = field(default_factory=list)
    verify_skipped: bool = False
    generated: bool = False
    error: str | None = None
    verify_error: str | None = None
    verify_fail_disposition: str | None = None
    started_dirty: bool = False
    # Paths already dirty at run-start that are only this workspace's own
    # manifests/lockfiles (a killed run's leftovers): they are upgraded over and
    # committed, so they must not read as the operator's uncommitted edits.
    adopted_dirty: frozenset[str] = frozenset()
    reverted_ok: bool = True
    elapsed_s: float | None = None
    # Pre-apply file bytes, so remediation hooks act only on what the apply
    # rewrote. Cleared once hooks run: a fleet run keeps every result, and
    # holding each workspace's lockfile bytes until the report is waste.
    pre_apply_snapshot: dict[Path, bytes] = field(default_factory=dict, repr=False, compare=False)
    # Repo-relative paths this workspace's apply wrote; the only paths a rollback
    # may touch, and the paths post-apply commit scopes to. Dropped after commit.
    owned_edits: dict[str, OwnedEdit] = field(default_factory=dict, repr=False, compare=False)
    # Repo-relative paths another writer changed during the run: never committed or reverted.
    foreign: list[str] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "path": str(self.workspace.path),
            "ecosystem": self.workspace.ecosystem,
            "manager": self.workspace.manager,
            "status": self.status,
            "changes": [c.to_json() for c in self.changes],
            "behind_latest": [c.to_json() for c in self.behind_latest],
            "overrides_audit": self.overrides_audit,
            "remediations": self.remediations,
            "verify_skipped": self.verify_skipped,
        }
        if self.error is not None:
            out["error"] = self.error
        if self.verify_error is not None:
            err = redact_secrets(self.verify_error)
            if len(err) > VERIFY_ERROR_MAX:
                # Keep the header line (names the step) and the tail (holds the error).
                head = err.splitlines()[0][:200]
                err = f"{head}\n...\n{err[-(VERIFY_ERROR_MAX - len(head) - 5) :]}"
            out["verify_error"] = err
        if self.verify_fail_disposition is not None:
            out["verify_fail_disposition"] = self.verify_fail_disposition
        if self.started_dirty:
            out["started_dirty"] = True
        if self.foreign:
            out["foreign"] = self.foreign
        if not self.reverted_ok:
            out["reverted_ok"] = False
        if self.elapsed_s is not None:
            out["elapsed_s"] = round(self.elapsed_s, 2)
        return out


@dataclass
class ActionBump:
    workflow: str
    action: str
    pin: str
    latest: str
    status: str = "ok"
    detail: str | None = None

    @property
    def report_only(self) -> bool:
        """True for rows apply never writes (newer major, SHA pin, canary hold)."""
        return "report only" in (self.detail or "").lower()

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "workflow": self.workflow,
            "action": self.action,
            "pin": self.pin,
            "latest": self.latest,
            "status": self.status,
        }
        if self.detail is not None:
            out["detail"] = self.detail
        return out


@dataclass
class RepoBundle:
    git_repo: Path
    label: str
    workspaces: list[WorkspaceResult] = field(default_factory=list)
    actions: list[ActionBump] = field(default_factory=list)
    actions_workflows_scanned: int = 0
    # Paths that already had uncommitted changes before apply touched the
    # checkout; a commit holding one would record the operator's edits too.
    pre_dirty: frozenset[str] = frozenset()

    def any_fail(self) -> bool:
        return any(w.status == "fail" for w in self.workspaces)

    def any_dirty_skip(self) -> bool:
        return any(
            w.status == "skip" and w.error and DIRTY_SKIP_MARKER in w.error for w in self.workspaces
        )

    def actions_summary(self) -> dict[str, int]:
        bumps = 0
        failures = 0
        behind_latest = 0
        policy_violations = 0
        lint_warnings = 0
        # Dedupe the bump count by the same (action, pin) key report.py uses to
        # dedupe displayed rows, so this counter equals the number of rows shown.
        seen: set[tuple[str, str]] = set()
        for ab in self.actions:
            if ab.status == "fail":
                failures += 1
                continue
            if ab.status == "warn":
                lint_warnings += 1
                continue
            if ab.status in ("policy", "policy-blocked"):
                policy_violations += 1
                continue
            detail_lower = (ab.detail or "").lower()
            # Count "newer major available; not auto-applied" as behind_latest,
            # not as an actionable bump. Other report-only cases (SHA-pin, no
            # floating major) are informational and excluded from both counters.
            if "newer major" in detail_lower and "not auto-applied" in detail_lower:
                key = (ab.action, ab.pin)
                if key not in seen:
                    seen.add(key)
                    behind_latest += 1
                continue
            if ab.report_only:
                continue
            if ab.pin != ab.latest:
                key = (ab.action, ab.pin)
                if key in seen:
                    continue
                seen.add(key)
                bumps += 1
        return {
            "workflows_scanned": self.actions_workflows_scanned,
            "bumps": bumps,
            "failures": failures,
            "behind_latest": behind_latest,
            "policy_violations": policy_violations,
            "lint_warnings": lint_warnings,
        }

    def to_json(self) -> dict[str, Any]:
        return {
            "git_repo": str(self.git_repo),
            "label": self.label,
            "workspaces": [w.to_json() for w in self.workspaces],
            "actions": [a.to_json() for a in self.actions],
            "actions_summary": self.actions_summary(),
        }
