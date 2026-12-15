"""A repository's own settings for suggestions: ``.relay/policy.toml`` (ADR-0014).

The file lives in the repository, so the team reviews changes to it like any other change. The
agent reads it locally and sends its text; Relay parses it here so there is one reading of it.

    [review]
    mode = "suggest"        # or "off"
    request_via = "github"  # or "chat"
    ignore = ["*.lock", "docs/"]

    [overlap]               # read once overlap detection lands
    mode = "dm"             # or "off"
    ignore = []

Pure functions, no I/O. ``ignore`` patterns use the CODEOWNERS dialect (``core/codeowners.py``).
"""

from __future__ import annotations

import tomllib
from collections.abc import Sequence
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from relayagents.core.codeowners import MAX_PATTERN_CHARS, matches

# The file comes from a repository, so its size and the size of each pattern are bounded.
MAX_POLICY_CHARS = 20_000
_Patterns = list[Annotated[str, StringConstraints(min_length=1, max_length=MAX_PATTERN_CHARS)]]


class ReviewPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["off", "suggest"] = "suggest"
    request_via: Literal["github", "chat"] = "github"
    ignore: _Patterns = Field(default_factory=list, max_length=500)


class OverlapPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["off", "dm"] = "dm"
    ignore: _Patterns = Field(default_factory=list, max_length=500)


class RepoPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    review: ReviewPolicy = Field(default_factory=ReviewPolicy)
    overlap: OverlapPolicy = Field(default_factory=OverlapPolicy)


def parse_policy(text: str | None) -> RepoPolicy:
    """The policy in ``text``; the defaults when there is no file or it is blank.

    A file that is not TOML, or that has a key or value this version does not know, raises
    ``ValueError`` with a one-line message. A misspelled ``mode = "of"`` must not silently leave
    suggestions switched on.
    """
    if text is None or not text.strip():
        return RepoPolicy()
    if len(text) > MAX_POLICY_CHARS:
        raise ValueError(f"the policy file is larger than {MAX_POLICY_CHARS} characters")
    try:
        return RepoPolicy.model_validate(tomllib.loads(text))
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(" ".join(str(exc).split())) from exc
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in err['loc']) or 'file'}: {err['msg']}"
            for err in exc.errors()
        )
        raise ValueError(" ".join(problems.split())) from exc


def is_ignored(patterns: Sequence[str], path: str) -> bool:
    """Is this repository-relative path covered by any of the ignore patterns?"""
    return any(matches(pattern, path) for pattern in patterns)
