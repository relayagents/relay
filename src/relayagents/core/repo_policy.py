"""A repository's own settings for suggestions: ``.relay/policy.toml`` (ADR-0014).

The file lives in the repository, so the team reviews changes to it like any other change. The
agent reads it locally and sends its text; Relay parses it here so there is one reading of it.

    [review]
    mode = "suggest"        # or "off"
    request_via = "github"  # or "chat"
    ignore = ["*.lock", "docs/"]

    [overlap]               # the watcher reads this from the default branch
    mode = "dm"             # or "off"
    ignore = ["generated/"] # replaces the default, which is LOCKFILES; [] ignores nothing

Pure functions, no I/O. ``ignore`` patterns use the CODEOWNERS dialect (``core/codeowners.py``).
"""

from __future__ import annotations

import tomllib
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from relayagents.core.codeowners import MAX_PATTERN_CHARS

# The file comes from a repository, so its size and the size of each pattern are bounded.
MAX_POLICY_CHARS = 20_000
_Patterns = list[Annotated[str, StringConstraints(min_length=1, max_length=MAX_PATTERN_CHARS)]]


# Two pull requests that both change a lockfile rarely need to talk, and one dependency update can
# touch the same lockfile as every other open pull request. docs/pr-watcher.md lists these.
LOCKFILES = (
    "*.lock",  # uv, Poetry, Cargo, Yarn, Bundler, Composer, Bun, CocoaPods, Nix, ...
    "package-lock.json",
    "npm-shrinkwrap.json",
    "pnpm-lock.yaml",
    "bun.lockb",
    "pylock.toml",
    "conda-lock.yml",
    "go.sum",
    "go.work.sum",
    "gradle.lockfile",
    "packages.lock.json",
    "Package.resolved",
    "Cartfile.resolved",
    "cabal.project.freeze",
    ".terraform.lock.hcl",
)


class ReviewPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["off", "suggest"] = "suggest"
    request_via: Literal["github", "chat"] = "github"
    ignore: _Patterns = Field(default_factory=list, max_length=500)


class OverlapPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["off", "dm"] = "dm"
    ignore: _Patterns = Field(default_factory=lambda: list(LOCKFILES), max_length=500)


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
