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

# No real path pattern is this long. Longer ones are dropped so that one line cannot be made
# arbitrarily expensive to match.
MAX_PATTERN_CHARS = 512

# What one rule may name. Real rules name a few people; without a limit, one line can make every
# file it matches expensive. An owner is a login, a team, or an email, and 320 characters is the
# longest valid email address.
MAX_OWNERS_PER_RULE = 100
MAX_OWNER_CHARS = 320

# One compiled path segment: literal characters as themselves, and these two markers. A backslash
# in the pattern makes the next character literal, so ``f\*o`` matches a file named ``f*o``.
_STAR = object()
_ONE = object()
_Segment = tuple[object, ...]
_ANY_DEPTH: _Segment = ("**",)  # "**": any number of path segments, including none


@dataclass(frozen=True)
class OwnerRule:
    pattern: str  # as written, escapes included
    owners: tuple[str, ...]  # as written, each once: "@login", "@org/team", or an email


@dataclass(frozen=True)
class _Compiled:
    segments: tuple[_Segment, ...]
    anchored: bool  # tied to the repository root
    min_rest: int  # path segments that must remain after the pattern is used up
    open_ended: bool  # whether more than ``min_rest`` segments may remain


def _compile_segment(raw: str) -> _Segment:
    out: list[object] = []
    chars = iter(raw)
    for ch in chars:
        if ch == "\\":
            out.append(next(chars, "\\"))
        elif ch == "*":
            out.append(_STAR)
        elif ch == "?":
            out.append(_ONE)
        else:
            out.append(ch)
    return tuple(out)


def _segment_matches(pattern: _Segment, name: str) -> bool:
    """Match one path segment: ``*`` is any run of characters, ``?`` is exactly one."""
    p = n = 0
    star, mark = -1, 0
    while n < len(name):
        if p < len(pattern) and pattern[p] is _STAR:
            star, mark = p, n
            p += 1
        elif p < len(pattern) and (pattern[p] is _ONE or pattern[p] == name[n]):
            p += 1
            n += 1
        elif star != -1:  # let the last ``*`` take one more character and try again
            mark += 1
            p, n = star + 1, mark
        else:
            return False
    return all(token is _STAR for token in pattern[p:])


@lru_cache(maxsize=4096)
def _compile(pattern: str) -> _Compiled | None:
    directory = pattern.endswith("/")
    body = pattern.rstrip("/")
    # A slash at the start or in the middle ties the pattern to the repository root.
    anchored = "/" in body
    raw = [s for s in body.split("/") if s]
    if not raw:
        return None
    last = raw[-1]
    if last == "**":
        # ``docs/**`` is everything beneath ``docs/``.
        while raw and raw[-1] == "**":
            raw.pop()
        min_rest, open_ended = 1, True
    elif directory:
        min_rest, open_ended = 1, True  # a directory owns what is inside it; we only see files
    elif last == "*" and anchored:
        # ``docs/*`` and ``/*``: the files directly inside, nothing deeper. A bare ``*`` has no
        # slash, so it is not anchored and matches every file.
        min_rest, open_ended = 0, False
    else:
        # A name, with or without wildcards, is that file, or that directory and all beneath it:
        # ``/apps/web-*`` owns everything inside ``apps/web-admin/``.
        min_rest, open_ended = 0, True
    segments = tuple(_ANY_DEPTH if s == "**" else _compile_segment(s) for s in raw)
    return _Compiled(segments, anchored, min_rest, open_ended)


def matches(pattern: str, path: str) -> bool:
    """Does a CODEOWNERS (or ignore) pattern cover this repository-relative file path?"""
    compiled = _compile(pattern)
    parts = [s for s in path.split("/") if s and s != "."]
    if compiled is None or not parts:
        return False
    # ``reached`` holds how many leading path segments the pattern so far can account for.
    reached = {0} if compiled.anchored else set(range(len(parts) + 1))
    for seg in compiled.segments:
        if seg is _ANY_DEPTH:
            reached = set(range(min(reached), len(parts) + 1))
        else:
            reached = {i + 1 for i in reached if i < len(parts) and _segment_matches(seg, parts[i])}
        if not reached:
            return False
    return any(
        rest >= compiled.min_rest and (compiled.open_ended or rest == compiled.min_rest)
        for rest in (len(parts) - i for i in reached)
    )


def _owners(tokens: Sequence[str]) -> tuple[str, ...]:
    """The usable owners, each once and in order. GitHub ignores case, so ``@Ada`` is ``@ada``."""
    first: dict[str, str] = {}
    for token in tokens:
        if len(token) <= MAX_OWNER_CHARS:
            first.setdefault(token.lower(), token)
            if len(first) == MAX_OWNERS_PER_RULE:
                break
    return tuple(first.values())


def parse_codeowners(text: str) -> list[OwnerRule]:
    """Rules in file order. Unusable lines are skipped, never fatal.

    A pattern with no owners is kept: it clears ownership for what it matches. A line that names
    owners, none of them usable, is skipped instead. Of a longer list, the first
    ``MAX_OWNERS_PER_RULE`` count: skipping that line would hand its files to an earlier rule.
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
        pattern = tokens[0]
        if pattern.startswith("!"):
            continue  # negation is not part of the CODEOWNERS dialect
        if len(pattern) > MAX_PATTERN_CHARS:
            continue
        owners = _owners(tokens[1:])
        if tokens[1:] and not owners:
            continue
        rules.append(OwnerRule(pattern=pattern, owners=owners))
    return rules


def owners_for(rules: Sequence[OwnerRule], path: str) -> tuple[str, ...]:
    """Owners from the last rule whose pattern matches; ``()`` when none does."""
    for rule in reversed(rules):
        if matches(rule.pattern, path):
            return rule.owners
    return ()
