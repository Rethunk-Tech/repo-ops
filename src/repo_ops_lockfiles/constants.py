"""Lockfile filenames by ecosystem."""

from __future__ import annotations

NODE_LOCKFILES = (
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "bun.lock",
    "bun.lockb",
    "package.json",
)
PY_LOCKFILES = (
    "uv.lock",
    "requirements.txt",
    "poetry.lock",
    "pdm.lock",
    "Pipfile.lock",
)
GO_LOCKFILES = ("go.sum", "go.mod", "tools.mod", "tools.sum")
RUST_LOCKFILES = ("Cargo.lock",)
DENO_LOCKFILES = ("deno.lock",)

DEP_SECTIONS = ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies")
# Sections a bump candidate set draws from; peers are declared ranges, not installs.
DIRECT_DEP_SECTIONS = DEP_SECTIONS[:3]

NODE_MANAGERS = frozenset({"yarn", "npm", "pnpm", "bun"})
PY_MANAGERS = frozenset({"uv", "pip-tools", "poetry", "pdm", "pipenv"})


def manifest_names_for_manager(manager: str) -> frozenset[str]:
    """Manifest basenames for a manager (the file a bump rewrites versions in).

    Used only for root workspaces (``rel == "."``), where there is no directory
    prefix to scope by, so the manifest must be matched by name to avoid a partial
    commit (lockfile staged, manifest dropped). A subdirectory workspace's prefix
    already captures its manifest.
    """
    if manager in NODE_MANAGERS:
        names = {"package.json"}
        if manager == "pnpm":
            names.add("pnpm-workspace.yaml")
        return frozenset(names)
    if manager in ("uv", "poetry", "pdm"):
        return frozenset({"pyproject.toml"})
    if manager == "pip-tools":
        return frozenset({"requirements.in"})
    if manager == "pipenv":
        return frozenset({"Pipfile"})
    if manager == "go":
        return frozenset({"go.mod", "go.work"})
    if manager == "rust":
        return frozenset({"Cargo.toml"})
    if manager == "deno":
        return frozenset({"deno.json", "deno.jsonc"})
    return frozenset()
