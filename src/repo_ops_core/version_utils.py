"""Pure version string utilities (semver normalize/compare)."""

from __future__ import annotations

import re


def normalize_version(v: str) -> str:
    stripped = re.sub(r"^[\s\^~>=<]+", "", v.strip())
    if stripped.startswith(("v", "V")):
        stripped = stripped[1:]
    return stripped.split("-")[0].split("+")[0]


def semver_tuple(v: str) -> tuple[int, ...]:
    parts: list[int] = []
    for p in normalize_version(v).split("."):
        m = re.match(r"(\d+)", p)
        parts.append(int(m.group(1)) if m else 0)
    return tuple(parts)


def version_parts(version: str) -> tuple[int, int, int, tuple[int, ...], int]:
    """Extract a padded (major, minor, patch, further segments, release) key from anywhere in *version*.

    Trailing zeros of the further segments are dropped, so ``1.2.3.0`` equals
    ``1.2.3``. The last component is 1 for a release and 0 for a prerelease, so a
    prerelease sorts below its release (an rc lock moves to the release).

    Unlike :func:`semver_tuple` (which normalizes a version string that
    starts with the number), this searches for the first digit run — needed
    for a manager's freeform ``latest`` string that may carry a leading
    ``v``/prefix or trailing metadata.
    """
    stripped = version.strip().lstrip("vV")
    match = re.search(r"\d+(?:\.\d+)*", stripped)
    if match is None:
        return (0, 0, 0, (), 1)
    parts = [int(part) for part in match.group(0).split(".")]
    padded = [*parts, 0, 0, 0][:3]
    extra = parts[3:]
    while extra and extra[-1] == 0:
        extra.pop()
    rest = stripped[match.end() :]
    is_release = 0 if rest.startswith("-") else 1
    return padded[0], padded[1], padded[2], tuple(extra), is_release


# Mirrors golang.org/x/mod/module.IsPseudoVersion, with the leading "v" optional.
_GO_PSEUDO_VERSION_RE = re.compile(
    r"^[vV]?\d+\.(?:0\.0-|\d+\.\d+-(?:[^+]*\.)?0\.)\d{14}-[A-Za-z0-9]+(?:\+[0-9A-Za-z-]+)?$"
)


def is_go_pseudo_version(version: str) -> bool:
    return _GO_PSEUDO_VERSION_RE.match(version.strip()) is not None


def semver_precedence(
    version: str, *, casefold_prerelease: bool = False
) -> tuple[tuple[int, ...], bool, tuple[tuple[int, int, str], ...]]:
    """Sort key following SemVer 2.0 precedence, prerelease identifiers included.

    A Go pseudo-version is a prerelease whose identifiers end in a fixed-width
    timestamp, so SemVer precedence alone orders it by base version, then time.
    *casefold_prerelease* compares prerelease identifiers case-insensitively (NuGet).
    """
    core, _, pre = version.strip().lstrip("vV").split("+")[0].partition("-")
    nums = list(semver_tuple(core))
    nums += [0] * (3 - len(nums))
    while len(nums) > 3 and nums[-1] == 0:
        nums.pop()
    if casefold_prerelease:
        pre = pre.lower()
    ids = tuple(
        (0, int(part), "") if part.isdigit() else (1, 0, part) for part in pre.split(".") if pre
    )
    return tuple(nums), not pre, ids


def _pad3(parts: list[str]) -> list[str]:
    return parts + ["0"] * (3 - len(parts))


def is_prerelease(version: str) -> bool:
    """Whether *version* carries a SemVer prerelease; a hyphen after ``+`` is build metadata."""
    return "-" in version.split("+", 1)[0]


def pep440_precedence(version: str) -> tuple:
    """:func:`semver_precedence` that also reads a PEP 440 ``a``/``b``/``rc``/``dev`` suffix as a prerelease."""
    # a/b/rc map to SemVer prerelease ids; dev gets a leading numeric id, which
    # SemVer orders below every alphanumeric one, so dev < a < b < rc < release.
    version = re.sub(
        r"^([\d.]*\d)\.post(\d+)",
        lambda m: f"{'.'.join(_pad3(m[1].split('.')))}.{m[2]}",
        version,
    )
    version = re.sub(r"^([\d.]*\d)\.?dev(\d*)", r"\1-0.dev\2", version)
    return semver_precedence(re.sub(r"^([\d.]*\d)\.?((?:a|b|rc)\d*)", r"\1-\2", version))


def _ceiling_parts(max_version: str) -> list[str]:
    return [p for p in max_version.strip().lstrip("vV").split(".") if p]


def ceiling_width(max_version: str) -> int:
    """How many components a hold ceiling pins: 1 major, 2 minor, 3 exact."""
    return len(_ceiling_parts(max_version))


def hold_ceiling_spec(max_version: str) -> str:
    """Return a PEP 440 upper-bound constraint for a hold ceiling."""
    parts = _ceiling_parts(max_version)
    padded = (parts + ["999999"] * 3)[:3]
    return "<=" + ".".join(padded)


def version_satisfies_ceiling(version: str, ceiling: str) -> bool:
    """Return True when *version* does not exceed a hold rule's *ceiling*.

    The ceiling is a version prefix: only the components it specifies are
    constrained, and any component the ceiling omits is unconstrained (an
    implicit "any"). So ``ceiling="6"`` means "major must be <= 6, any
    minor/patch" (blocks a major-7 bump); ``ceiling="5.9"`` means "major < 5,
    or major == 5 and minor <= 9, any patch"; ``ceiling="5.9.2"`` is an exact
    cap.

    Component-wise comparison against the ceiling's own length: the first
    differing component decides; if *version*'s prefix equals the ceiling
    exactly, it satisfies (remaining, unconstrained components are free).

    A ceiling with a prerelease (a Go pseudo-version, NuGet's ``81.0.5-ngd.0``)
    is an exact cap with full SemVer precedence: its numeric prefix is shared by
    every later prerelease and by the release itself, so prefix semantics would
    never block one.
    """
    if is_go_pseudo_version(ceiling) or "-" in ceiling:
        return semver_precedence(version) <= semver_precedence(ceiling)
    v_parts = semver_tuple(version)
    c_parts = semver_tuple(ceiling)
    for v_part, c_part in zip(v_parts, c_parts, strict=False):
        if v_part < c_part:
            return True
        if v_part > c_part:
            return False
    # zip() stops at the shorter tuple; if nothing decided it above, every
    # shared component matched the ceiling exactly, so it's satisfied
    # regardless of which side ran out of components first.
    return True
