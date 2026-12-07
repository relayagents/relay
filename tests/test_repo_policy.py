"""`.relay/policy.toml`: how a repository tunes or switches off suggestions (ADR-0014)."""

from __future__ import annotations

import pytest

from relayagents.core.repo_policy import RepoPolicy, is_ignored, parse_policy


def test_defaults_when_missing() -> None:
    p = parse_policy(None)
    assert (p.review.mode, p.review.request_via, p.review.ignore, p.overlap.mode) == (
        "suggest",
        "github",
        [],
        "dm",
    )
    assert parse_policy("   \n") == p
    assert parse_policy("# only a comment\n") == p


def test_full_file() -> None:
    p = parse_policy(
        '[review]\nmode = "off"\nrequest_via = "chat"\nignore = ["*.lock", "docs/"]\n'
        '[overlap]\nmode = "off"\nignore = ["generated/"]\n'
    )
    assert (p.review.mode, p.review.request_via, p.overlap.mode) == ("off", "chat", "off")
    assert is_ignored(p.review.ignore, "uv.lock")
    assert is_ignored(p.review.ignore, "docs/a/b.md")
    assert not is_ignored(p.review.ignore, "src/a.py")
    assert p.overlap.ignore == ["generated/"]


def test_a_partial_file_keeps_the_other_defaults() -> None:
    p = parse_policy('[review]\nignore = ["*.md"]\n')
    assert isinstance(p, RepoPolicy)
    assert (p.review.mode, p.review.request_via, p.overlap.mode) == ("suggest", "github", "dm")


@pytest.mark.parametrize(
    "text",
    [
        '[review]\nmode = "maybe"\n',  # not a known mode
        '[reviews]\nmode = "off"\n',  # misspelled section
        '[review]\nmodes = "off"\n',  # misspelled key
        '[review]\nignore = "*.lock"\n',  # a string where a list belongs
        "not toml [",
    ],
)
def test_bad_policy_raises_value_error(text: str) -> None:
    with pytest.raises(ValueError) as exc:
        parse_policy(text)
    assert "\n" not in str(exc.value)  # one line, fit for an error message


def test_nothing_is_ignored_without_patterns() -> None:
    assert not is_ignored([], "uv.lock")


def test_oversized_policy_is_refused() -> None:
    # The text comes from a repository file; keep it, and every pattern in it, to a sane size.
    with pytest.raises(ValueError, match="larger than 20000 characters"):
        parse_policy("# " + "x" * 20_000)
    with pytest.raises(ValueError, match=r"review\.ignore"):
        parse_policy(f'[review]\nignore = ["{"a" * 513}"]\n')
    with pytest.raises(ValueError, match=r"review\.ignore"):
        parse_policy('[review]\nignore = [""]\n')
    assert parse_policy(f'[review]\nignore = ["{"a" * 512}"]\n').review.ignore == ["a" * 512]
