"""Tests for pure version utilities."""

from repo_ops_core.requirement import requirement_satisfied
from repo_ops_core.version_utils import (
    hold_ceiling_spec,
    normalize_version,
    semver_tuple,
    version_parts,
)


def test_normalize_version_strips_prefixes_and_prerelease():
    assert normalize_version("^1.2.3") == "1.2.3"
    assert normalize_version("~>=2.0.0-beta") == "2.0.0"
    assert normalize_version("1.0") == "1.0"


def test_semver_tuple_parses_and_zero_fills():
    assert semver_tuple("1.2.3") == (1, 2, 3)
    assert semver_tuple("^2.0") == (2, 0)
    assert semver_tuple("foo") == (0,)
    assert semver_tuple("") == (0,)


def test_normalize_version_strips_leading_v():
    assert normalize_version("v4.1.0") == "4.1.0"
    assert normalize_version("v10.0.0") == "10.0.0"


def test_semver_tuple_v_prefixed():
    # v4.1.0 must parse as (4,1,0), not (0,1,0)
    assert semver_tuple("v4.1.0") == (4, 1, 0)
    assert semver_tuple("v4.1.0") == semver_tuple("4.1.0")
    # ordering must hold across major versions
    assert semver_tuple("v10.0.0") > semver_tuple("v9.0.0")


def test_semver_tuple_uppercase_V_prefix():
    # V1.2.3 must parse as (1,2,3), not (0,2,3)    assert semver_tuple("V1.2.3") == (1, 2, 3)
    assert normalize_version("V1.2.3") == "1.2.3"


def test_hold_ceiling_spec_pads_to_three_components():
    assert hold_ceiling_spec("6") == "<=6.999999.999999"
    assert hold_ceiling_spec("5.9") == "<=5.9.999999"
    assert hold_ceiling_spec("1.2.3") == "<=1.2.3"


def test_normalize_version_space_after_operator_and_build_metadata():
    # ">= 1.2.3": operator then space    assert normalize_version(">= 1.2.3") == "1.2.3"
    assert semver_tuple(">= 1.2.3") == (1, 2, 3)
    # "1.2.3+build.1": build metadata must be stripped    assert normalize_version("1.2.3+build.1") == "1.2.3"
    assert semver_tuple("1.2.3+build.1") == (1, 2, 3)


def test_version_parts_orders_prerelease_below_release() -> None:
    assert not (version_parts("1.2.3") <= version_parts("1.2.3-rc.1"))
    assert version_parts("1.2.3-rc.1") < version_parts("1.2.3")
    assert requirement_satisfied("1.2.3", "==1.2.3-rc.1", default_operator="==") is False


def test_pep440_precedence_orders_post_extra_component_and_prerelease():
    from repo_ops_core.version_utils import pep440_precedence as p

    assert p("1.0") < p("1.0.post1") < p("1.0.post2") < p("1.1")
    assert p("1.2.3.4") < p("1.2.3.5")
    assert p("1.2.3") < p("1.2.3.1")
    assert p("1.2.3") == p("1.2.3.0")
    assert p("1.0.dev1") < p("1.0a1") < p("1.0b1") < p("1.0rc1") < p("1.0")
    assert p("1.0.dev1") < p("1.0.dev2")


def test_version_parts_without_digits_sorts_lowest() -> None:
    assert version_parts("latest") == (0, 0, 0, (), 1)


def test_ceiling_width_ignores_v_prefix_and_empty_parts() -> None:
    from repo_ops_core.version_utils import ceiling_width

    assert [ceiling_width(c) for c in ("5", "v5.4", "5.", "1.2.3")] == [1, 2, 1, 3]
