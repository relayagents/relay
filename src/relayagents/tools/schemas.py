"""Input/output models for every tool. These are the contract; the generators derive
JSON Schema (MCP), CLI options, and OpenAPI from them."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator

from relayagents.core.events import Event
from relayagents.core.protocols import MemoryHit
from relayagents.core.store import check_since


class ToolInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ToolOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ---- recall ---------------------------------------------------------------------------------


class RecallInput(ToolInput):
    query: str = Field(description="Natural-language question or keywords.")
    limit: int = Field(default=10, ge=1, le=50)
    kinds: list[Literal["graph", "vector", "event"]] | None = Field(
        default=None, description="Restrict to some legs of hybrid search."
    )


class RecallOutput(ToolOutput):
    hits: list[MemoryHit]


# ---- items ----------------------------------------------------------------------------------

ItemStatus = Literal["open", "in_progress", "blocked", "closed", "all"]


class ActionItem(BaseModel):
    id: str
    title: str
    assignee: str | None
    status: str
    due: datetime | None = None
    details: str | None = None
    meeting_id: str | None = None
    source_event_id: str
    updated_at: datetime


class MyItemsInput(ToolInput):
    status: ItemStatus = "open"
    limit: int = Field(default=50, ge=1, le=200)


class ItemsInput(ToolInput):
    assignee: str | None = Field(default=None, description="User id, or 'me'. Omit for everyone.")
    status: ItemStatus = "open"
    limit: int = Field(default=50, ge=1, le=200)


class ItemsOutput(ToolOutput):
    items: list[ActionItem]


# ---- events ---------------------------------------------------------------------------------


class EventsInput(ToolInput):
    since: Annotated[str | None, AfterValidator(check_since)] = Field(
        default="24h", description="ISO timestamp or relative window like 24h, 7d."
    )
    type: list[str] | None = Field(
        default=None, description="Event types to include, e.g. decision.made."
    )
    thread: str | None = Field(default=None, description="thread_id to filter by.")
    actor: str | None = Field(
        default=None, description="Actor id, or 'me' for you and your agents."
    )
    text: str | None = Field(default=None, description="Substring filter on event text.")
    include_tool_calls: bool = Field(
        default=False, description="Include tool.called/tool.result audit events."
    )
    limit: int = Field(default=50, ge=1, le=500)


class EventsOutput(ToolOutput):
    events: list[Event]


# ---- report ---------------------------------------------------------------------------------


class ReportInput(ToolInput):
    text: str = Field(description="What you did, in one or two sentences.")
    item_id: str | None = Field(
        default=None, description="An existing action item this relates to (see my_items)."
    )
    link: str | None = Field(default=None, description="PR, commit, doc, or issue URL.")
    close_item: bool = Field(default=False, description="Also close the action item.")


class ReportOutput(ToolOutput):
    event_id: str
    closed_item_id: str | None = None


# ---- ask ------------------------------------------------------------------------------------


class AskInput(ToolInput):
    user: str = Field(description="Teammate to ask (their user id, with or without a leading @).")
    question: str
    thread_id: str | None = Field(default=None, description="Continue an existing conversation.")
    wait_s: int = Field(
        default=0,
        ge=0,
        le=600,
        description="Block up to this long for an answer; 0 returns immediately.",
    )


class AskOutput(ToolOutput):
    task_id: str
    thread_id: str
    question_id: str
    to_agent: str
    state: str
    answer: str | None = None


# ---- request_approval -----------------------------------------------------------------------


class RequestApprovalInput(ToolInput):
    action: str = Field(description="Plain-language description of what will happen if approved.")
    action_type: str = Field(
        default="generic",
        description="Policy key, e.g. github.issue.create (see docs/permissions.md).",
    )
    details: dict[str, Any] = Field(default_factory=dict)
    wait: bool = Field(default=True, description="Block until resolved or timeout.")
    timeout_s: int = Field(
        default=3600,
        ge=1,
        le=3600,
        description="How long to wait; the approval itself expires at the same time.",
    )


class RequestApprovalOutput(ToolOutput):
    approval_id: str
    status: Literal["pending", "approved", "denied", "expired"]
    edited_action: str | None = None
    requested_of: str
    notified: bool = Field(
        description="Whether the human was reached in Slack. If false, they must resolve via the CLI or REST."
    )


# ---- decisions ------------------------------------------------------------------------------


class Decision(BaseModel):
    id: str
    statement: str
    topic: str | None
    rationale: str | None = None
    decided_by: list[str] = Field(default_factory=list)
    decided_at: datetime
    supersedes: str | None = None
    superseded_by: str | None = None
    source_event_id: str


class DecisionsInput(ToolInput):
    topic: str | None = Field(default=None, description="Substring match on topic or statement.")
    since: Annotated[str | None, AfterValidator(check_since)] = None
    limit: int = Field(default=50, ge=1, le=200)


class DecisionsOutput(ToolOutput):
    decisions: list[Decision]


# ---- post -----------------------------------------------------------------------------------


class PostInput(ToolInput):
    text: str
    channel: str | None = Field(
        default=None, description="Channel id; defaults to the team channel."
    )
    as_agent: bool = Field(
        default=True,
        description="Attribute the post to your agent ('posted by X's agent'). Posting as the human is forbidden.",
    )


class PostOutput(ToolOutput):
    channel: str
    ts: str
    event_id: str


# ---- suggest --------------------------------------------------------------------------------

MAX_PATHS = 500
MAX_PATH_CHARS = 1024
MAX_AUTHORS = 500
MAX_AUTHOR_CHARS = 320  # the longest valid email address


class SuggestInput(ToolInput):
    repo: str = Field(
        pattern=r"^[\w.-]+/[\w.-]+$", max_length=200, description="Repository as owner/name."
    )
    paths: list[str] = Field(
        min_length=1,
        description=(
            f"Changed paths, relative to the repository root, at most {MAX_PATHS}. Output of"
            " `git diff --name-only` given as one string, a path per line, is split."
        ),
    )
    kind: Literal["review"] = Field(
        default="review", description="What to suggest. 'review' ranks possible reviewers."
    )
    pr: int | None = Field(default=None, ge=1, description="Pull request number, once it is open.")
    summary: str | None = Field(
        default=None, max_length=300, description="One line on what the change does."
    )
    codeowners: str | None = Field(
        default=None,
        max_length=200_000,
        description="Text of the repository's CODEOWNERS file, if it has one.",
    )
    policy: str | None = Field(
        default=None,
        max_length=20_000,
        description="Text of .relay/policy.toml, if the repository has one.",
    )
    authors: dict[str, int] = Field(
        default_factory=dict,
        description="Recent authors of the changed paths: git author email -> number of commits.",
    )
    limit: int = Field(default=3, ge=1, le=10, description="How many candidates to return.")

    @field_validator("paths")
    @classmethod
    def _check_paths(cls, paths: list[str]) -> list[str]:
        seen: dict[str, None] = {}
        for entry in paths:
            # An agent may hand over `git diff --name-only` output whole: one path per line.
            lines = [line.strip() for line in entry.splitlines()] if entry.strip() else [""]
            for line in lines:
                if not line and len(lines) > 1:
                    continue  # blank lines inside a pasted block
                path = line.removeprefix("./").lstrip("/")
                if not path or len(path) > MAX_PATH_CHARS:
                    raise ValueError(f"each path must be 1 to {MAX_PATH_CHARS} characters")
                if any(ord(ch) < 32 or ord(ch) == 127 for ch in path):
                    raise ValueError("a path cannot contain control characters")
                seen.setdefault(path)  # a path given twice is one changed file
        if len(seen) > MAX_PATHS:
            raise ValueError(f"at most {MAX_PATHS} paths")
        return list(seen)

    @field_validator("authors")
    @classmethod
    def _check_authors(cls, authors: dict[str, int]) -> dict[str, int]:
        if len(authors) > MAX_AUTHORS:
            raise ValueError(f"at most {MAX_AUTHORS} authors")
        for who, commits in authors.items():
            if not 1 <= len(who) <= MAX_AUTHOR_CHARS:
                raise ValueError(f"each author must be 1 to {MAX_AUTHOR_CHARS} characters")
            if not 0 <= commits <= 1_000_000:
                raise ValueError("commit counts must be between 0 and 1000000")
        return authors


class NeedsReview(BaseModel):
    value: bool
    reason: str


class ReviewerCandidate(BaseModel):
    user: str = Field(description="Relay user id.")
    github_login: str | None = Field(description="Their GitHub login, when Relay knows it.")
    score: float = Field(description="Ranks candidates against each other; not a probability.")
    reasons: list[str]


class SuggestOutput(ToolOutput):
    suggestion_id: str | None = Field(
        description="Pass this to resolve_suggestion. None when the repository's policy turns suggestions off."
    )
    needs_review: NeedsReview
    candidates: list[ReviewerCandidate]
    unmapped: list[str] = Field(
        description="Owners and authors that match no Relay user (or more than one)."
    )
    request_via: Literal["github", "chat"] = Field(
        description="Where this repository wants review requests to go."
    )


# ---- resolve_suggestion ---------------------------------------------------------------------


class ResolveSuggestionInput(ToolInput):
    suggestion_id: str = Field(max_length=40)
    outcome: Literal["accepted", "changed", "declined"]
    chosen: str | None = Field(
        default=None,
        max_length=64,
        description="User id of the person picked. Required for 'changed'; defaults to the top candidate for 'accepted'.",
    )
    reason: Literal["wrong_person", "no_review_needed", "later", "other"] | None = Field(
        default=None, description="Why it was declined. Required for 'declined'."
    )


class ResolveSuggestionOutput(ToolOutput):
    event_id: str
    status: str = Field(description="accepted, changed, or declined, as recorded.")
