"""CODEOWNERS patterns are matched in Relay, so every agent gets the same answer (ADR-0014)."""

from __future__ import annotations

import time

import pytest

from relayagents.core.codeowners import OwnerRule, matches, parse_codeowners
from relayagents.core.suggestions import match_paths


def owners_for(rules: list[OwnerRule], path: str) -> tuple[str, ...]:
    """The owners `suggest` finds for one path."""
    return match_paths([path], [], rules, cpu_seconds=5)[path]


@pytest.mark.parametrize(
    ("pattern", "path", "expected"),
    [
        ("*", "a/b/c.py", True),
        ("*.js", "a.js", True),
        ("*.js", "src/deep/b.js", True),
        ("*.js", "src/b.jsx", False),
        ("/build/logs/", "build/logs/x/y.log", True),
        ("/build/logs/", "src/build/logs/x.log", False),
        ("docs/*", "docs/getting-started.md", True),
        ("docs/*", "docs/build-app/troubleshooting.md", False),
        ("apps/", "apps/a.py", True),
        ("apps/", "src/apps/b/c.py", True),
        ("/docs/", "docs/a.md", True),
        ("/docs/", "src/docs/a.md", False),
        ("/apps/github", "apps/github/x.py", True),
        ("/apps/github", "apps/github", True),
        ("/apps/github", "apps/githubx/x.py", False),
        ("**/logs", "build/logs/a.log", True),
        ("**/logs", "logs/a.log", True),
        ("src/**/test_*.py", "src/a/b/test_x.py", True),
        ("src/**/test_*.py", "src/test_x.py", True),
        ("src/**/test_*.py", "lib/src/a/test_x.py", False),
        ("my dir/", "my dir/a.txt", True),
        ("README.md", "README.md", True),
        ("README.md", "docs/README.md", True),
        ("/README.md", "docs/README.md", False),
        ("file?.txt", "file1.txt", True),
        ("file?.txt", "file/.txt", False),
        ("a.b", "axb", False),
        ("docs/**", "docs/a/b/c.md", True),
        # A wildcard in the last segment still names a directory and all beneath it. Only a last
        # segment that is exactly "*" means direct children and nothing deeper.
        ("f*", "foo/bar", True),
        ("f*", "bar/foo/baz", True),
        ("f*", "bar/baz", False),
        ("/f*", "foo/bar/baz", True),
        ("/f*", "bar/foo", False),
        ("/apps/web-*", "apps/web-admin/src/x.ts", True),
        ("/apps/web-*", "apps/api/src/x.ts", False),
        ("foo/*", "foo/bar", True),
        ("foo/*", "foo/bar/baz", False),
        ("/*", "foo", True),
        ("/*", "foo/bar", False),
        ("*.js", "vendor/lib.js/readme.txt", True),
        # A backslash makes the next character literal.
        ("f\\*o", "f*o", True),
        ("f\\*o", "foo", False),
        ("f\\?o", "f?o", True),
        ("f\\?o", "foo", False),
        ("my\\ dir/", "my dir/a.txt", True),
    ],
)
def test_matches(pattern: str, path: str, expected: bool) -> None:
    assert matches(pattern, path) is expected


def test_last_matching_rule_wins_and_empty_owners_clear() -> None:
    rules = parse_codeowners(
        "# owners\n"
        "\n"
        "*            @ada\n"
        "/apps/       @grace linus@example.com  # trailing comment\n"
        "/apps/github\n"
        "!negated     @ada\n"
        "my\\ dir/     @linus\n"
    )
    assert [r.pattern for r in rules] == ["*", "/apps/", "/apps/github", "my\\ dir/"]
    assert owners_for(rules, "README.md") == ("@ada",)
    assert owners_for(rules, "apps/x.py") == ("@grace", "linus@example.com")
    assert owners_for(rules, "apps/github/y.py") == ()
    assert owners_for(rules, "my dir/notes.txt") == ("@linus",)


def test_an_owner_named_twice_on_a_line_is_one_owner() -> None:
    # GitHub ignores case in logins, team names, and emails. The first spelling is kept.
    (rule,) = parse_codeowners("* @Ada @ada @relayagents/core ada@example.com @Relayagents/Core\n")
    assert rule.owners == ("@Ada", "@relayagents/core", "ada@example.com")


def test_a_rule_keeps_its_first_hundred_owners() -> None:
    names = [f"@user-{i}" for i in range(5000)]
    (rule,) = parse_codeowners("* @user-0 @USER-0 " + " ".join(names) + "\n")
    assert rule.owners == tuple(names[:100])


def test_overlong_owners_are_dropped() -> None:
    longest = "@" + "a" * 319
    rules = parse_codeowners(f"* @ada\n/src/ {longest}a @grace {longest}\n/docs/ {longest}a\n")
    # "/docs/" named owners and none is usable. Kept, it would read as "nobody owns docs/", so it
    # is skipped like any other line that cannot be used.
    assert [(r.pattern, r.owners) for r in rules] == [
        ("*", ("@ada",)),
        ("/src/", ("@grace", longest)),
    ]


def test_no_rules_no_owners() -> None:
    assert owners_for(parse_codeowners(""), "a.py") == ()


def test_windows_line_endings_and_tabs() -> None:
    rules = parse_codeowners("*.py\t@ada\r\n/docs/\t@grace\r\n")
    assert owners_for(rules, "src/a.py") == ("@ada",)
    assert owners_for(rules, "docs/a.md") == ("@grace",)


def test_crafted_patterns_cannot_stall_the_matcher() -> None:
    # The file comes from a repository, which may be one nobody on the team wrote. A pattern must
    # never cost more than (pattern length x path length), however it is written.
    n = 40
    deep = "/".join(["**", "a"] * n) + "/zzz"
    stars = "*a" * n + "*b"
    started = time.perf_counter()
    assert matches(deep, "/".join(["a"] * 40) + "/b.py") is False
    assert matches(stars, "a" * 60 + ".py") is False
    assert time.perf_counter() - started < 0.5


def test_overlong_patterns_are_skipped() -> None:
    rules = parse_codeowners(f"* @ada\n/{'a' * 512} @grace\n/{'b' * 511} @linus\n")
    assert [r.pattern for r in rules] == ["*", "/" + "b" * 511]


def test_a_wildcard_directory_rule_beats_an_earlier_catch_all() -> None:
    rules = parse_codeowners("* @ada\n/packages/ui-* @grace\n")
    assert owners_for(rules, "packages/ui-button/src/index.ts") == ("@grace",)
    assert owners_for(rules, "packages/core/src/index.ts") == ("@ada",)
