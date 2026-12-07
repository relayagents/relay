"""CODEOWNERS parsing and path matching, in GitHub's dialect.

Relay matches the patterns itself so that every agent gets the same owners for the same file
(ADR-0014). The dialect is gitignore's, minus negation and character ranges, with one difference
GitHub documents: ``docs/*`` covers the files directly inside ``docs/`` and nothing deeper.

Pure functions, no I/O. Paths are relative to the repository root and use ``/``.

The file being matched comes from a repository, which the team may not have written, so matching
never uses regular expressions: a pattern costs at most (pattern length x path length) however it
is written. A regex built from ``*a*a*a*b`` or ``**/a/**/a/**`` backtracks for minutes.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache

_TOKEN = re.compile(r"(?:\\.|[^\s\\])+")  # linear: the two alternatives cannot overlap
_ESCAPE = re.compile(r"\\(.)")

# No real path pattern is this long. Longer ones are dropped so that one line cannot be made
# arbitrarily expensive to match.
MAX_PATTERN_CHARS = 512


@dataclass(frozen=True)
class OwnerRule:
    pattern: str
    owners: tuple[str, ...]  # as written: "@login", "@org/team", or an email


@dataclass(frozen=True)
class _Compiled:
    segments: tuple[str, ...]  # "**" stands for any number of path segments, including none
    anchored: bool  # tied to the repository root
    min_rest: int  # path segments that must remain after the pattern is used up
    open_ended: bool  # whether more than ``min_rest`` segments may remain


def _segment_matches(pattern: str, name: str) -> bool:
    """Match one path segment: ``*`` is any run of characters, ``?`` is exactly one."""
    p = n = 0
    star, mark = -1, 0
    while n < len(name):
        if p < len(pattern) and pattern[p] == "*":
            star, mark = p, n
            p += 1
        elif p < len(pattern) and pattern[p] in ("?", name[n]):
            p += 1
            n += 1
        elif star != -1:  # let the last ``*`` take one more character and try again
            mark += 1
            p, n = star + 1, mark
        else:
            return False
    return all(ch == "*" for ch in pattern[p:])


@lru_cache(maxsize=4096)
def _compile(pattern: str) -> _Compiled | None:
    directory = pattern.endswith("/")
    body = pattern.rstrip("/")
    # A slash at the start or in the middle ties the pattern to the repository root.
    anchored = "/" in body
    segments = [s for s in body.split("/") if s]
    if not segments:
        return None
    last = segments[-1]
    if last == "**":
        # ``docs/**`` is everything beneath ``docs/``.
        while segments and segments[-1] == "**":
            segments.pop()
        min_rest, open_ended = 1, True
    elif directory:
        min_rest, open_ended = 1, True  # a directory owns what is inside it; we only see files
    elif "*" in last or "?" in last:
        min_rest, open_ended = 0, False  # ``docs/*`` and ``*.js`` name files, not directories
    else:
        min_rest, open_ended = 0, True  # a plain name is that file, or all beneath that directory
    return _Compiled(tuple(segments), anchored, min_rest, open_ended)


def matches(pattern: str, path: str) -> bool:
    """Does a CODEOWNERS (or ignore) pattern cover this repository-relative file path?"""
    compiled = _compile(pattern)
    parts = [s for s in path.split("/") if s and s != "."]
    if compiled is None or not parts:
        return False
    # ``reached`` holds how many leading path segments the pattern so far can account for.
    reached = {0} if compiled.anchored else set(range(len(parts) + 1))
    for seg in compiled.segments:
        if seg == "**":
            reached = set(range(min(reached), len(parts) + 1))
        else:
            reached = {i + 1 for i in reached if i < len(parts) and _segment_matches(seg, parts[i])}
        if not reached:
            return False
    return any(
        rest >= compiled.min_rest and (compiled.open_ended or rest == compiled.min_rest)
        for rest in (len(parts) - i for i in reached)
    )


def parse_codeowners(text: str) -> list[OwnerRule]:
    """Rules in file order. Unusable lines are skipped, never fatal.

    A pattern with no owners is kept: it clears ownership for what it matches.
    """
    rules: list[OwnerRule] = []
    for raw in text.splitlines():
        tokens: list[str] = []
        for token in _TOKEN.findall(raw):
            if token.startswith("#"):
                break  # the rest of the line is a comment
            tokens.append(token)
        if not tokens:
            continue
        pattern = _ESCAPE.sub(r"\1", tokens[0])
        if pattern.startswith("!"):
            continue  # negation is not part of the CODEOWNERS dialect
        if len(pattern) > MAX_PATTERN_CHARS:
            continue
        rules.append(OwnerRule(pattern=pattern, owners=tuple(tokens[1:])))
    return rules


def owners_for(rules: Sequence[OwnerRule], path: str) -> tuple[str, ...]:
    """Owners from the last rule whose pattern matches; ``()`` when none does."""
    for rule in reversed(rules):
        if matches(rule.pattern, path):
            return rule.owners
    return ()
