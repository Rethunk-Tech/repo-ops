from __future__ import annotations

import pytest

from repo_ops_core.requirement import requirement_satisfied


def test_caret_default_treats_bare_version_as_range() -> None:
    assert requirement_satisfied("2.31.0", "2.28.0", default_operator="^") is True
    assert requirement_satisfied("3.0.0", "2.28.0", default_operator="^") is False
    assert requirement_satisfied("2.31.0", "==2.28.0", default_operator="^") is False


def test_exact_default_treats_bare_version_as_pin() -> None:
    assert requirement_satisfied("2.31.0", "2.31.0", default_operator="==") is True
    assert requirement_satisfied("2.32.0", "2.31.0", default_operator="==") is False
    assert requirement_satisfied("3.0.0", ">=2.31.0", default_operator="==") is True


def test_explicit_caret_is_independent_of_default() -> None:
    assert requirement_satisfied("2.31.0", "^2.28.0", default_operator="==") is True
    assert requirement_satisfied("3.0.0", "^2.28.0", default_operator="==") is False


def test_wildcard_and_empty_requirements_match() -> None:
    assert requirement_satisfied("1.0.0", "*", default_operator="^") is True
    assert requirement_satisfied("1.0.0", "", default_operator="==") is True


def test_pep440_compatible_release_uses_all_but_last_digit() -> None:
    assert requirement_satisfied("2.32.0", "~=2.31", default_operator="==") is True
    assert requirement_satisfied("3.0.0", "~=2.31", default_operator="==") is False


def test_poetry_tilde_one_component_allows_minor() -> None:
    assert requirement_satisfied("1.9.0", "~1", default_operator="^") is True
    assert requirement_satisfied("2.0.0", "~1", default_operator="^") is False


def test_inequality_zero_zero_caret_and_unparseable_constraints() -> None:
    assert requirement_satisfied("1.0.0", "!=1.0.0", default_operator="==") is False
    assert requirement_satisfied("1.0.1", "!=1.0.0", default_operator="==") is True
    assert requirement_satisfied("0.0.1", "^0.0.1", default_operator="^") is True
    assert requirement_satisfied("0.0.2", "^0.0.1", default_operator="^") is False
    assert requirement_satisfied("latest", "==1.0.0", default_operator="==") is False


def test_caret_on_short_versions_and_wildcards():
    sat = requirement_satisfied
    assert sat("0.9.0", "^0", default_operator="^") is True
    assert sat("1.0.0", "^0", default_operator="^") is False
    assert sat("0.0.9", "^0.0", default_operator="^") is True
    assert sat("0.1.0", "^0.0", default_operator="^") is False
    assert sat("1.2.9", "==1.2.*", default_operator="==") is True
    assert sat("1.3.0", "==1.2.*", default_operator="==") is False
    assert sat("1.3.0", "!=1.2.*", default_operator="==") is True
    assert sat("1.2.4", "!=1.2.*", default_operator="==") is False


def test_fourth_version_segment_is_compared() -> None:
    assert requirement_satisfied("1.2.3.4", "==1.2.3", default_operator="==") is False
    assert requirement_satisfied("1.2.3.0", "==1.2.3", default_operator="==") is True
    assert requirement_satisfied("1.2.3.4", ">1.2.3", default_operator="==") is True


@pytest.mark.parametrize(
    ("version", "requirement", "expected"),
    [
        ("3.0.0", ">=1.0 <2.0", False),
        ("1.5.0", ">= 1.0, < 2.0", True),
        ("1.3.0", "1.2.*", False),
        ("1.2.9", "1.2.*", True),
        ("2.0.0", "(>=1.0)", True),
        ("2.0.0", "(>=1.0,<2)", False),
    ],
)
def test_every_constraint_wildcard_and_parentheses_are_read(
    version: str, requirement: str, expected: bool
) -> None:
    assert requirement_satisfied(version, requirement, default_operator="^") is expected
