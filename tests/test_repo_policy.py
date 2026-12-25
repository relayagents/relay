"""`.relay/policy.toml`: how a repository tunes or switches off suggestions (ADR-0014)."""

from __future__ import annotations

import pytest

from relayagents.core.codeowners import matches
from relayagents.core.repo_policy import LOCKFILES, OverlapPolicy, RepoPolicy, parse_policy


def test_defaults_when_missing() -> None:
    p = parse_policy(None)
    assert (p.review.mode, p.review.request_via, p.review.ignore) == ("suggest", "github", [])
    assert parse_policy("   \n") == p
    assert parse_policy("# only a comment\n") == p


def test_full_file() -> None:
    p = parse_policy('[review]\nmode = "off"\nrequest_via = "chat"\nignore = ["*.lock", "docs/"]\n')
    assert (p.review.mode, p.review.request_via) == ("off", "chat")
    assert p.review.ignore == ["*.lock", "docs/"]


def test_a_partial_file_keeps_the_other_defaults() -> None:
    p = parse_policy('[review]\nignore = ["*.md"]\n')
    assert isinstance(p, RepoPolicy)
    assert (p.review.mode, p.review.request_via) == ("suggest", "github")


def test_overlap_ignores_lockfiles_unless_the_file_lists_its_own() -> None:
    assert parse_policy(None).overlap == OverlapPolicy(mode="dm", ignore=list(LOCKFILES))
    assert parse_policy('[overlap]\nmode = "off"\n').overlap.ignore == list(LOCKFILES)
    assert parse_policy('[overlap]\nignore = ["generated/"]\n').overlap.ignore == ["generated/"]
    assert parse_policy("[overlap]\nignore = []\n").overlap.ignore == []
    assert parse_policy(None).review.ignore == []  # a lockfile still needs its reviewer


@pytest.mark.parametrize(
    "path, ignored",
    [
        ("uv.lock", True),
        ("web/yarn.lock", True),
        ("apps/site/package-lock.json", True),
        ("pnpm-lock.yaml", True),
        ("services/api/go.sum", True),
        ("App.xcodeproj/project.xcworkspace/xcshareddata/swiftpm/Package.resolved", True),
        ("infra/.terraform.lock.hcl", True),
        ("package.json", False),
        ("go.mod", False),
        ("src/lock.py", False),
    ],
)
def test_the_default_list_covers_lockfiles_and_not_manifests(path: str, ignored: bool) -> None:
    assert any(matches(pattern, path) for pattern in LOCKFILES) is ignored


@pytest.mark.parametrize(
    "text",
    [
        '[review]\nmode = "maybe"\n',  # not a known mode
        '[reviews]\nmode = "off"\n',  # misspelled section
        '[overlap]\nmode = "of"\n',  # a typo must not leave overlap messages on
        '[review]\nmodes = "off"\n',  # misspelled key
        '[review]\nignore = "*.lock"\n',  # a string where a list belongs
        "not toml [",
    ],
)
def test_bad_policy_raises_value_error(text: str) -> None:
    with pytest.raises(ValueError) as exc:
        parse_policy(text)
    assert "\n" not in str(exc.value)  # one line, fit for an error message


def test_oversized_policy_is_refused() -> None:
    # The text comes from a repository file; keep it, and every pattern in it, to a sane size.
    with pytest.raises(ValueError, match="larger than 20000 characters"):
        parse_policy("# " + "x" * 20_000)
    with pytest.raises(ValueError, match=r"review\.ignore"):
        parse_policy(f'[review]\nignore = ["{"a" * 513}"]\n')
    with pytest.raises(ValueError, match=r"review\.ignore"):
        parse_policy('[review]\nignore = [""]\n')
    assert parse_policy(f'[review]\nignore = ["{"a" * 512}"]\n').review.ignore == ["a" * 512]
