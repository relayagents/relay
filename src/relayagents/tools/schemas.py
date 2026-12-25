"""Input/output models for every tool. These are the contract; the generators derive
JSON Schema (MCP), CLI options, and OpenAPI from them."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from relayagents.core.events import Event
from relayagents.core.protocols import MemoryHit
from relayagents.core.store import check_since, search_terms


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
    task_id: str | None = Field(
        default=None, description="A2A task id when the teammate has a registered agent."
    )
    thread_id: str
    question_id: str
    to_agent: str | None = Field(
        default=None, description="The agent that also received the question, if any."
    )
    state: str = Field(
        description="A2A task state, or 'human_only' when no agent exists and only the person is told."
    )
    notified: bool = Field(
        default=False,
        description="Whether the person was reached in Slack. With no agent and no DM, nobody was told; the question is still recorded.",
    )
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


ApprovalStatus = Literal["pending", "approved", "denied", "expired"]


class RequestApprovalOutput(ToolOutput):
    approval_id: str
    status: ApprovalStatus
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
    attribution: str = Field(
        description="Who the decision belongs to, ready to show: 'Team decision in meeting \"Weekly sync\"' "
        "for a meeting's decision, else the named deciders or 'Team decision'."
    )
    meeting_id: str | None = Field(
        default=None, description="Meeting the decision was made in; None if a caller published it."
    )
    meeting_title: str | None = None
    decided_by: list[str] = Field(
        default_factory=list,
        description="Deciders a caller named when publishing. Always empty for a meeting's "
        "decision: that is the team's, not one speaker's.",
    )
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
# All paths together, as sent. The other two limits do not bound the work: one path repeated for
# megabytes is still one path. 400 characters each for a full list, and as much as `codeowners`.
MAX_PATHS_TOTAL_CHARS = 200_000
MAX_AUTHORS = 500
MAX_AUTHOR_CHARS = 320  # the longest valid email address
MAX_TOPICS = 5  # each one is a search of the event log
MAX_TOPIC_CHARS = 80


_GIT_ESCAPES = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13, '"': 34, "\\": 92}


def _git_unquote(name: str) -> str:
    """Read a file name the way git printed it.

    Without ``core.quotepath=off``, git wraps a name that has non-ASCII or special characters in
    double quotes and writes those bytes as backslash escapes: ``"docs/caf\\303\\251.md"``. Taken
    literally that string matches no CODEOWNERS pattern, so the file would silently get no owner.
    """
    if len(name) < 2 or not (name.startswith('"') and name.endswith('"')):
        return name
    body = name[1:-1]
    out = bytearray()
    i = 0
    while i < len(body):
        ch = body[i]
        if ch != "\\":
            out += ch.encode()
            i += 1
        elif body[i + 1 : i + 4].isdigit() and len(body[i + 1 : i + 4]) == 3:
            try:
                out.append(int(body[i + 1 : i + 4], 8))
            except ValueError as exc:  # not octal, or above \\377
                raise ValueError("a quoted path has an escape git would not write") from exc
            i += 4
        elif body[i + 1 : i + 2] in _GIT_ESCAPES:
            out.append(_GIT_ESCAPES[body[i + 1]])
            i += 2
        else:
            raise ValueError("a quoted path has an escape git would not write")
    try:
        return out.decode()
    except UnicodeDecodeError as exc:
        raise ValueError("a quoted path is not valid UTF-8") from exc


class _ReviewNeeds(BaseModel):
    """The fields only ``kind="review"`` requires, checked apart so that leaving one out gives the
    error of any other required field."""

    repo: str
    paths: list[str] = Field(min_length=1)


class SuggestInput(ToolInput):
    repo: str | None = Field(
        default=None,
        pattern=r"^[\w.-]+/[\w.-]+$",
        max_length=200,
        description="Repository as owner/name. Required for a review.",
    )
    paths: list[str] = Field(
        default_factory=list,
        max_length=MAX_PATHS,
        description=(
            "Changed paths (required for a review), or the files a question is about,"
            f" relative to the repository root, at most {MAX_PATHS} and"
            f" {MAX_PATHS_TOTAL_CHARS} characters in total. Output of"
            " `git diff --name-only` given as one string, a path per line, is split, and names"
            " git printed in quotes are read as git wrote them."
        ),
    )
    kind: Literal["review", "contact"] = Field(
        default="review",
        description=(
            "What to suggest. 'review' ranks possible reviewers of a change. 'contact' ranks who"
            " knows about something, and needs at least one topic or path."
        ),
    )
    topics: list[str] = Field(
        default_factory=list,
        max_length=MAX_TOPICS,
        description=(
            f"For a contact: up to {MAX_TOPICS} short topics to look up in team memory, such as"
            " 'ingest queue'. Every word of a topic must match, so send other wordings as"
            " separate topics."
        ),
    )
    pr: int | None = Field(
        default=None, ge=1, description="For a review: pull request number, once it is open."
    )
    pr_author: str | None = Field(
        default=None,
        max_length=100,
        description="For a review: GitHub login of the pull request's author, who is never suggested.",
    )
    summary: str | None = Field(
        default=None,
        max_length=300,
        description="One line on what the change does, or what your human needs to know.",
    )
    codeowners: str | None = Field(
        default=None,
        max_length=200_000,
        description="Text of the repository's CODEOWNERS file, if it has one.",
    )
    policy: str | None = Field(
        default=None,
        max_length=20_000,
        description="For a review: text of .relay/policy.toml, if the repository has one.",
    )
    authors: dict[str, int] = Field(
        default_factory=dict,
        description="Recent authors of the paths: git author email -> number of commits.",
    )
    limit: int = Field(default=3, ge=1, le=10, description="How many candidates to return.")

    @model_validator(mode="after")
    def _fields_fit_the_kind(self) -> Self:
        if self.kind == "review":
            _ReviewNeeds.model_validate(self.model_dump(exclude_unset=True, exclude_none=True))
        elif not self.topics and not self.paths:
            raise ValueError("kind=contact needs at least one topic or path")
        for name in ("topics",) if self.kind == "review" else ("pr", "pr_author", "policy"):
            if getattr(self, name):
                raise ValueError(f"{name} does not apply to kind={self.kind}")
        for name in ("codeowners", "authors"):
            if getattr(self, name) and not self.paths:
                raise ValueError(f"{name} needs paths: it says who knows those files")
        return self

    @field_validator("topics")
    @classmethod
    def _check_topics(cls, topics: list[str]) -> list[str]:
        seen: dict[str, str] = {}
        for entry in topics:
            topic = " ".join(entry.split())
            if len(topic) > MAX_TOPIC_CHARS:
                raise ValueError(f"each topic must be at most {MAX_TOPIC_CHARS} characters")
            if not search_terms(topic):
                raise ValueError(
                    f"topic {topic!r} has no word of three or more letters or digits to search for"
                )
            seen.setdefault(topic.lower(), topic)  # a topic given twice is one topic
        return list(seen.values())

    @field_validator("paths")
    @classmethod
    def _check_paths(cls, paths: list[str]) -> list[str]:
        total = sum(len(entry) for entry in paths)
        if total > MAX_PATHS_TOTAL_CHARS:
            raise ValueError(
                f"paths are {total} characters in total; send at most {MAX_PATHS_TOTAL_CHARS}"
            )
        seen: dict[str, None] = {}
        for entry in paths:
            # An agent may hand over `git diff --name-only` output whole: one path per line.
            lines = [line.strip() for line in entry.splitlines()] if entry.strip() else [""]
            for line in lines:
                if len(seen) > MAX_PATHS:
                    break
                if not line and len(lines) > 1:
                    continue  # blank lines inside a pasted block
                path = _git_unquote(line).removeprefix("./").lstrip("/")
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
    event_id: str | None = Field(
        description="The recorded suggestion. None when the repository's policy turns suggestions off."
    )
    needs_review: NeedsReview | None = Field(description="None for a contact.")
    candidates: list[ReviewerCandidate]
    unmapped: list[str] = Field(
        description="Owners and authors that match no Relay user (or more than one)."
    )
    request_via: Literal["github", "chat"] | None = Field(
        description="Where this repository wants review requests to go. None for a contact."
    )
