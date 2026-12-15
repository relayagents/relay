# Reviewer Suggestions Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** An agent that has opened a pull request can ask Relay who should review it, get ranked teammates with reasons, and report what its human decided, with every suggestion and outcome stored as events.

**Architecture:** Two new tools in the registry (`suggest`, `resolve_suggestion`) backed by pure, deterministic code: a CODEOWNERS matcher, a repository policy parser, and a scoring function. Suggestions and outcomes are two new event types; two projection tables hold open suggestions and per-person acceptance counts, and `relay replay` rebuilds both. Relay sends nothing to anyone in this plan and reads nothing from GitHub: the agent supplies the changed paths, the CODEOWNERS and policy file text, and recent authors from `git log`.

**Tech Stack:** Python 3.12, Pydantic v2, SQLAlchemy async, Alembic, FastAPI, pytest on SQLite. No new dependencies (`tomllib` is in the standard library).

**Spec:** `docs/adr/0014-communication-suggestions.md`, decisions 1 to 5 and 8. Decisions 6 and 7 (watcher changes, overlap detection) are **not** in this plan; see "Later plans" at the end.

## Global Constraints

- No model calls anywhere in this feature (ADR-0002, ADR-0014 constraint 1).
- No new dependency. Ask before adding one (`CLAUDE.md`).
- Tools are defined only in `src/relayagents/tools/registry.py`; MCP, CLI, and REST are generated from it.
- Every state change is an appended event; projections must be rebuildable by `relay replay`.
- Relay never sends a message to another person in this plan. `suggest` only returns data.
- Scores rank candidates. They are not probabilities; never describe them as such in output or docs.
- People who cannot be mapped to a Relay user are returned in `unmapped`, never guessed.
- Fixtures are synthetic: use the test team `ada`, `grace`, `linus` and made-up logins and emails.
- CLI input types are limited to scalars, `list[str]`, and `dict` (passed as a JSON string). Do not put nested models in a tool's input.
- Run after every task: `uv run pytest -q` and `uv run ruff check src tests && uv run ruff format --check src tests`.
- Commits are small and conventional (`feat(core): ...`), one per task, following `CLAUDE.md`.
- Migration number: `main` has `0003`; open PR #43 adds `0004_standup_claims`. Use the next free number at execution time and set `down_revision` to the one before it. This plan writes `000N`.

## Review Focus

1. **The requester is the only owner and the only author.** Expected: `needs_review.value` is true, `candidates` is empty, and the call succeeds. Test in Task 6.
2. **One person appears under several identities** (login in CODEOWNERS, two emails in `git log`). Expected: one candidate, with the commits summed. Tests in Tasks 5 and 6.
3. **CODEOWNERS has lines Relay cannot use** (a team handle, an unknown email, a pattern with no owners, a comment after the owners). Expected: bad lines are skipped or reported in `unmapped`; a pattern with no owners clears ownership; nothing raises. Tests in Tasks 3 and 6.
4. **A suggestion is resolved twice, by another person, or with an unknown user.** Expected: a clear `ToolError`, no second event, counts unchanged. Test in Task 6.
5. **The log already holds a duplicate `suggestion.resolved`.** Expected: `projections.rebuild` counts the first one only, and gives the same counts as live application. Test in Task 2.

---

## File Structure

| File | Responsibility |
|---|---|
| `src/relayagents/core/events.py` (modify) | `SuggestionCandidate`, `SuggestionMade`, `SuggestionResolved` |
| `src/relayagents/core/models.py` (modify) | `SuggestionRow`, `SuggestionStatRow` projections |
| `src/relayagents/core/migrations/versions/000N_suggestions.py` (create) | the two tables |
| `src/relayagents/core/projections.py` (modify) | apply and rebuild for the two tables; `suggestion_stats()` reader |
| `src/relayagents/core/codeowners.py` (create) | pattern matching and CODEOWNERS parsing; pure |
| `src/relayagents/core/repo_policy.py` (create) | parse `.relay/policy.toml` text; pure |
| `src/relayagents/core/suggestions.py` (create) | map identities to users; score reviewers |
| `src/relayagents/core/config.py`, `.env.example` (modify) | three scoring settings |
| `src/relayagents/tools/{schemas,handlers,registry,mcp}.py` (modify) | the two tools |
| `src/relayagents/core/permissions.py` (modify) | `relay.suggest`, `github.pr.request_review` |
| `src/relayagents/agent_plugin/skills/relay/SKILL.md` (modify) | when and how an agent uses the tools |
| `docs/suggestions.md` (create), `README.md`, `docs/data-model.md`, `docs/permissions.md`, `docs/agent-contract.md`, `docs/roadmap.md` (modify) | docs that tests keep in sync, plus the policy file reference |
| `tests/test_codeowners.py`, `tests/test_repo_policy.py`, `tests/test_suggestions.py` (create); `tests/test_events.py`, `tests/test_tool_surface.py` (modify) | tests |

---

### Task 1: Event types `suggestion.made` and `suggestion.resolved`

**Files:**
- Modify: `src/relayagents/core/events.py` (payload classes before `AnyPayload`; add both to `AnyPayload` and `__all__`)
- Modify: `tests/test_events.py` (`SAMPLES`)
- Modify: `docs/data-model.md` (two rows in "Event types")

**Interfaces:**
- Produces:

```python
class SuggestionCandidate(BaseModel):          # model_config = ConfigDict(extra="forbid")
    user: str                                  # Relay user id
    score: float = Field(ge=0)
    reasons: list[str] = Field(default_factory=list)

class SuggestionMade(Payload):
    type: Literal["suggestion.made"] = "suggestion.made"
    suggestion_id: str
    kind: Literal["review"] = "review"
    repo: str                                  # "owner/name"
    pr: int | None = None
    paths: list[str] = Field(default_factory=list)
    summary: str | None = None
    needs_review: bool
    needs_review_reason: str
    candidates: list[SuggestionCandidate] = Field(default_factory=list)
    unmapped: list[str] = Field(default_factory=list)

class SuggestionResolved(Payload):
    type: Literal["suggestion.resolved"] = "suggestion.resolved"
    suggestion_id: str
    outcome: Literal["accepted", "changed", "declined"]
    chosen: str | None = None                  # Relay user id
    reason: Literal["wrong_person", "no_review_needed", "later", "other"] | None = None
```

- [ ] **Step 1: Add the failing samples** to `SAMPLES` in `tests/test_events.py`:

```python
"suggestion.made": ev.SuggestionMade(
    suggestion_id="sug_1",
    repo="relayagents/relay",
    pr=7,
    paths=["src/api/auth.py"],
    summary="Tighten token checks",
    needs_review=True,
    needs_review_reason="changed files outside the ignore list",
    candidates=[ev.SuggestionCandidate(user="grace", score=1.1, reasons=["code owner of 1 of 1 changed files"])],
    unmapped=["@relayagents/core"],
),
"suggestion.resolved": ev.SuggestionResolved(
    suggestion_id="sug_1", outcome="changed", chosen="linus"
),
```

- [ ] **Step 2: Run** `uv run pytest -q tests/test_events.py`. Expected: FAIL, `module 'relayagents.core.events' has no attribute 'SuggestionMade'`.
- [ ] **Step 3: Add the three classes** exactly as in Interfaces, add `SuggestionMade | SuggestionResolved` to `AnyPayload`, and the three names to `__all__`. Do **not** add either type to `PUBLISHABLE_TYPES` in `api/routes/events.py`: they are produced only by the tools.
- [ ] **Step 4: Add the rows** to `docs/data-model.md`:

```markdown
| `suggestion.made` | `suggestion_id, kind, repo, pr, paths, summary, needs_review, needs_review_reason, candidates, unmapped` | `suggest` |
| `suggestion.resolved` | `suggestion_id, outcome (accepted/changed/declined), chosen, reason` | `resolve_suggestion` |
```

- [ ] **Step 5: Run** `uv run pytest -q tests/test_events.py tests/test_docs.py`. Expected: PASS.
- [ ] **Step 6: Commit** `feat(core): suggestion.made and suggestion.resolved events`.

---

### Task 2: Projections for suggestions and acceptance counts

**Files:**
- Modify: `src/relayagents/core/models.py` (after `DecisionRow`)
- Create: `src/relayagents/core/migrations/versions/000N_suggestions.py`
- Modify: `src/relayagents/core/projections.py`
- Modify: `docs/data-model.md` ("Tables": add `suggestions`, `suggestion_stats` to the projection row)
- Test: `tests/test_suggestions.py`

**Interfaces:**
- Consumes: `SuggestionMade`, `SuggestionResolved` (Task 1).
- Produces:

```python
class SuggestionRow(Base):                     # __tablename__ = "suggestions"
    id: Mapped[str]                            # String(40), primary key
    kind: Mapped[str]                          # String(16)
    requester: Mapped[str]                     # String(64), index; event.actor.user_id
    top_candidate: Mapped[str | None]          # String(64); candidates[0].user or None
    status: Mapped[str]                        # String(16), default "open"; then the outcome
    chosen: Mapped[str | None]                 # String(64)
    source_event_id: Mapped[str]               # String(40)
    created_at: Mapped[datetime]               # TZDateTime
    resolved_at: Mapped[datetime | None]       # TZDateTime

class SuggestionStatRow(Base):                 # __tablename__ = "suggestion_stats"
    user_id: Mapped[str]                       # String(64), primary key
    kind: Mapped[str]                          # String(16), primary key
    accepted: Mapped[int]                      # Integer, default 0
    rejected: Mapped[int]                      # Integer, default 0

# core/projections.py
async def suggestion_stats(session: AsyncSession, kind: str) -> dict[str, tuple[int, int]]:
    """user_id -> (accepted, rejected)"""
```

Counting rule, applied in `projections.apply` for `SuggestionResolved` (ignore the event if the row is missing or its status is not `"open"`):

| Outcome | Effect |
|---|---|
| `accepted` or `changed`, with `chosen` | `chosen` gets `accepted + 1` |
| `changed`, and `top_candidate` is set and differs from `chosen` | `top_candidate` gets `rejected + 1` |
| `declined` with reason `wrong_person`, and `top_candidate` is set | `top_candidate` gets `rejected + 1` |
| `declined` with any other reason | no counts change |

- [ ] **Step 1: Write the failing tests** in `tests/test_suggestions.py`. Build events with `Event.new(..., actor=Actor.agent("ada.claude-code"), source="api", thread_id="sug_1")`, append with `EventStore(session).append`, and call `projections.apply`, as `tests/test_store.py::test_append_query_and_projections` does.

```python
async def test_resolution_updates_counts(services):
    # sug_1: candidates grace (top), linus; resolved changed -> linus
    # sug_2: candidates grace (top); resolved declined, reason wrong_person
    # sug_3: candidates grace (top); resolved declined, reason no_review_needed
    # sug_4: candidates grace (top); resolved accepted, chosen grace
    assert await projections.suggestion_stats(session, "review") == {
        "grace": (1, 2),
        "linus": (1, 0),
    }
    row = await session.get(SuggestionRow, "sug_1")
    assert (row.requester, row.top_candidate, row.status, row.chosen) == ("ada", "grace", "changed", "linus")

async def test_duplicate_resolution_counts_once_and_rebuild_matches(services):
    # sug_1 accepted (chosen grace), then a second suggestion.resolved for sug_1 (declined, wrong_person)
    live = await projections.suggestion_stats(session, "review")
    assert live == {"grace": (1, 0)}
    await projections.rebuild(session, EventStore(session))
    assert await projections.suggestion_stats(session, "review") == live

async def test_resolution_for_unknown_suggestion_is_ignored(services):
    # only a suggestion.resolved for "sug_missing"
    assert await projections.suggestion_stats(session, "review") == {}
```

- [ ] **Step 2: Run** `uv run pytest -q tests/test_suggestions.py`. Expected: FAIL on the `SuggestionRow` import.
- [ ] **Step 3: Add the two models** to `core/models.py` as in Interfaces, and update the module docstring's list of projections.
- [ ] **Step 4: Write the migration** `000N_suggestions.py` (`op.create_table` for both tables, an index on `suggestions.requester`, `downgrade` drops both). Follow the header format of `0002_unique_slack_user_id.py`.
- [ ] **Step 5: Extend `projections.apply`** with branches for both payloads per the counting rule, add both tables to `rebuild`'s deletes, and add `suggestion_stats`.
- [ ] **Step 6: Run** `uv run pytest -q tests/test_suggestions.py tests/test_store.py`. Expected: PASS.
- [ ] **Step 7: Verify the migration applies:** `rm -f /tmp/relay-plan.db && RELAY_DATABASE_URL=sqlite+aiosqlite:////tmp/relay-plan.db uv run alembic upgrade head`. Expected: ends at revision `000N` with no error.
- [ ] **Step 8: Update `docs/data-model.md`** Tables row to `` `action_items`, `decisions`, `suggestions`, `suggestion_stats` ``, and the `--rebuild-projections` help text in `cli/main.py` to name the new tables.
- [ ] **Step 9: Commit** `feat(core): projections for suggestions and acceptance counts`.

---

### Task 3: CODEOWNERS matcher

**Files:**
- Create: `src/relayagents/core/codeowners.py`
- Test: `tests/test_codeowners.py`

**Interfaces:**
- Produces:

```python
@dataclass(frozen=True)
class OwnerRule:
    pattern: str
    owners: tuple[str, ...]        # as written, leading "@" kept

def matches(pattern: str, path: str) -> bool: ...
def parse_codeowners(text: str) -> list[OwnerRule]: ...
def owners_for(rules: Sequence[OwnerRule], path: str) -> tuple[str, ...]:
    """Owners from the LAST rule whose pattern matches; () if none matches."""
```

Matching rules (GitHub's CODEOWNERS dialect; paths are repo-relative with `/`, no leading slash):

- A pattern that starts with `/`, or has a `/` anywhere before its last character, is anchored to the repository root. Any other pattern matches at any depth.
- A trailing `/` means a directory: it matches everything beneath it.
- `*` matches within one path segment, `?` one character, `**` any number of segments.
- A pattern whose last segment has no wildcard matches that path and everything beneath it. A pattern ending in `/*` matches direct children only.
- Parsing: skip blank lines and lines starting with `#`; a `#` token after the owners starts a comment; `\ ` is an escaped space inside a pattern, and the parser stores the pattern unescaped (`matches` never sees a backslash); skip lines whose pattern starts with `!`; a pattern with no owners is kept as a rule with `owners=()`.

- [ ] **Step 1: Write the failing tests:**

```python
@pytest.mark.parametrize(("pattern", "path", "expected"), [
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
    ("my dir/", "my dir/a.txt", True),
])
def test_matches(pattern, path, expected):
    assert matches(pattern, path) is expected

def test_last_matching_rule_wins_and_empty_owners_clear():
    rules = parse_codeowners(
        "# owners\n"
        "*            @ada\n"
        "/apps/       @grace linus@example.com  # trailing comment\n"
        "/apps/github\n"
        "!negated     @ada\n"
        "my\\ dir/     @linus\n"
    )
    assert [r.pattern for r in rules] == ["*", "/apps/", "/apps/github", "my dir/"]
    assert owners_for(rules, "README.md") == ("@ada",)
    assert owners_for(rules, "apps/x.py") == ("@grace", "linus@example.com")
    assert owners_for(rules, "apps/github/y.py") == ()

def test_no_rules_no_owners():
    assert owners_for(parse_codeowners(""), "a.py") == ()
```

- [ ] **Step 2: Run** `uv run pytest -q tests/test_codeowners.py`. Expected: FAIL, module not found.
- [ ] **Step 3: Implement** the three functions. Translate each pattern to one compiled regular expression (cache with `functools.lru_cache`); do not use `fnmatch`, whose `*` crosses `/`.
- [ ] **Step 4: Run** the tests. Expected: PASS.
- [ ] **Step 5: Commit** `feat(core): CODEOWNERS pattern matcher`.

---

### Task 4: Repository policy parser

**Files:**
- Create: `src/relayagents/core/repo_policy.py`
- Test: `tests/test_repo_policy.py`

**Interfaces:**
- Consumes: `codeowners.matches` (Task 3) for ignore globs.
- Produces:

```python
class ReviewPolicy(BaseModel):                 # extra="forbid"
    mode: Literal["off", "suggest"] = "suggest"
    request_via: Literal["github", "chat"] = "github"
    ignore: list[str] = Field(default_factory=list)

class OverlapPolicy(BaseModel):                # extra="forbid"; read by the overlap plan
    mode: Literal["off", "dm"] = "dm"
    ignore: list[str] = Field(default_factory=list)

class RepoPolicy(BaseModel):                   # extra="forbid"
    review: ReviewPolicy = Field(default_factory=ReviewPolicy)
    overlap: OverlapPolicy = Field(default_factory=OverlapPolicy)

def parse_policy(text: str | None) -> RepoPolicy:
    """None or blank -> defaults. Invalid TOML or an unknown key -> ValueError with a one-line message."""

def is_ignored(policy_ignore: Sequence[str], path: str) -> bool: ...
```

- [ ] **Step 1: Write the failing tests:**

```python
def test_defaults_when_missing():
    p = parse_policy(None)
    assert (p.review.mode, p.review.request_via, p.review.ignore, p.overlap.mode) == ("suggest", "github", [], "dm")
    assert parse_policy("   \n") == p

def test_full_file():
    p = parse_policy('[review]\nmode = "off"\nrequest_via = "chat"\nignore = ["*.lock", "docs/"]\n[overlap]\nmode = "off"\n')
    assert (p.review.mode, p.review.request_via, p.overlap.mode) == ("off", "chat", "off")
    assert is_ignored(p.review.ignore, "uv.lock") and is_ignored(p.review.ignore, "docs/a/b.md")
    assert not is_ignored(p.review.ignore, "src/a.py")

@pytest.mark.parametrize("text", ['[review]\nmode = "maybe"\n', '[reviews]\nmode = "off"\n', "not toml ["])
def test_bad_policy_raises_value_error(text):
    with pytest.raises(ValueError):
        parse_policy(text)
```

- [ ] **Step 2: Run** `uv run pytest -q tests/test_repo_policy.py`. Expected: FAIL, module not found.
- [ ] **Step 3: Implement** with `tomllib.loads` and `RepoPolicy.model_validate`; convert `tomllib.TOMLDecodeError` and `pydantic.ValidationError` into `ValueError`.
- [ ] **Step 4: Run** the tests. Expected: PASS.
- [ ] **Step 5: Commit** `feat(core): parse .relay/policy.toml`.

---

### Task 5: Identity mapping and reviewer scoring

**Files:**
- Create: `src/relayagents/core/suggestions.py`
- Modify: `src/relayagents/core/config.py` (after the digest settings), `.env.example`
- Test: `tests/test_suggestions.py`

**Interfaces:**
- Produces:

```python
# core/config.py
suggest_weight_ownership: float = 1.0
suggest_weight_familiarity: float = 1.0
suggest_outcome_prior: float = Field(default=5.0, gt=0)

# core/suggestions.py
@dataclass(frozen=True)
class Scored:
    user: str
    score: float
    reasons: tuple[str, ...]

async def resolve_identities(
    session: AsyncSession, identities: Iterable[str]
) -> tuple[dict[str, str], list[str]]:
    """Returns (identity -> user_id, sorted unmapped identities)."""

def score_reviewers(
    *,
    paths: Sequence[str],
    owners_by_path: Mapping[str, Sequence[str]],   # path -> user ids
    commits_by_user: Mapping[str, int],            # user id -> commits on these paths
    total_commits: int,                            # all authors, mapped or not
    stats: Mapping[str, tuple[int, int]],          # user id -> (accepted, rejected)
    requester: str,
    w_ownership: float,
    w_familiarity: float,
    prior: float,
) -> list[Scored]: ...
```

Identity rules, case-insensitive, tried in this order for each identity after stripping a leading `@`:

1. Contains `/` (a team handle such as `org/team`): unmapped.
2. Matches `^(?:\d+\+)?([A-Za-z0-9-]+)@users\.noreply\.github\.com$`: look up the captured login in `users.github_login`.
3. Contains `@`: look up in `users.email`.
4. Otherwise: look up in `users.github_login`.

Scoring, for every user that owns a path or has commits, except `requester`:

```
ownership   = (number of paths the user owns) / len(paths)
familiarity = commits_by_user[user] / total_commits      (0 when total_commits is 0)
factor      = (accepted + prior) / (accepted + rejected + prior)
score       = round((w_ownership * ownership + w_familiarity * familiarity) * factor, 3)
```

Drop users whose score is 0. Sort by score descending, then user id ascending. Reasons, in this order and with this exact wording, each only when it applies:

- `f"code owner of {n} of {len(paths)} changed files"`
- `f"wrote {c} of the last {total_commits} commits to these files"`
- `f"earlier suggestions accepted {accepted} of {accepted + rejected} times"` (only when `accepted + rejected > 0`)

- [ ] **Step 1: Write the failing tests** (append to `tests/test_suggestions.py`):

```python
def test_score_reviewers_ranks_and_explains():
    paths = ["src/api/auth.py", "src/api/users.py", "docs/x.md", "README.md"]
    out = score_reviewers(
        paths=paths,
        owners_by_path={p: (["ada", "grace"] if p.startswith("src/api/") else ["ada"]) for p in paths},
        commits_by_user={"grace": 12, "linus": 6, "ada": 2},
        total_commits=20,
        stats={"linus": (1, 17)},
        requester="ada",
        w_ownership=1.0, w_familiarity=1.0, prior=5.0,
    )
    assert [(s.user, s.score) for s in out] == [("grace", 1.1), ("linus", 0.078)]
    assert out[0].reasons == (
        "code owner of 2 of 4 changed files",
        "wrote 12 of the last 20 commits to these files",
    )
    assert out[1].reasons == (
        "wrote 6 of the last 20 commits to these files",
        "earlier suggestions accepted 1 of 18 times",
    )

def test_score_reviewers_requester_only_gives_no_candidates():
    assert score_reviewers(
        paths=["a.py"], owners_by_path={"a.py": ["ada"]}, commits_by_user={"ada": 3},
        total_commits=3, stats={}, requester="ada", w_ownership=1.0, w_familiarity=1.0, prior=5.0,
    ) == []

async def test_resolve_identities(services, team):
    # set grace: github_login="Grace-GH", email="grace@example.com"; linus: github_login="linus-gh"
    mapped, unmapped = await resolve_identities(session, [
        "@grace-gh", "GRACE@example.com", "1234+grace-gh@users.noreply.github.com",
        "linus-gh", "@relayagents/core", "stranger@example.com",
    ])
    assert mapped == {
        "@grace-gh": "grace", "GRACE@example.com": "grace",
        "1234+grace-gh@users.noreply.github.com": "grace", "linus-gh": "linus",
    }
    assert unmapped == ["@relayagents/core", "stranger@example.com"]
```

For the fixture setup, update `UserRow.github_login` and `UserRow.email` directly in a session.

- [ ] **Step 2: Run** `uv run pytest -q tests/test_suggestions.py`. Expected: FAIL on the import.
- [ ] **Step 3: Add the three settings** to `Settings` and matching lines to `.env.example` (`RELAY_SUGGEST_WEIGHT_OWNERSHIP=1.0`, `RELAY_SUGGEST_WEIGHT_FAMILIARITY=1.0`, `RELAY_SUGGEST_OUTCOME_PRIOR=5.0`), with a one-line comment that they tune reviewer ranking.
- [ ] **Step 4: Implement** `resolve_identities` (one query that loads users with a login or email, matched in Python) and `score_reviewers`.
- [ ] **Step 5: Run** the tests. Expected: PASS.
- [ ] **Step 6: Commit** `feat(core): map identities to members and score reviewers`.

---

### Task 6: The `suggest` and `resolve_suggestion` tools

**Files:**
- Modify: `src/relayagents/tools/schemas.py`, `src/relayagents/tools/handlers.py`, `src/relayagents/tools/registry.py`
- Modify: `src/relayagents/tools/mcp.py` (the `open_world_hint` tuple)
- Modify: `src/relayagents/core/permissions.py`, `docs/permissions.md`
- Modify: `README.md` (tool table), `docs/agent-contract.md` (the tool list on line 16), `src/relayagents/agent_plugin/skills/relay/SKILL.md` (tools table rows only; behavior comes in Task 7)
- Modify: `tests/test_tool_surface.py` (`EXPECTED`)
- Test: `tests/test_suggestions.py`

**Interfaces:**
- Consumes: everything from Tasks 1 to 5.
- Produces:

```python
class SuggestInput(ToolInput):
    repo: str = Field(pattern=r"^[\w.-]+/[\w.-]+$", description="Repository as owner/name.")
    paths: list[str] = Field(min_length=1, max_length=500, description="Changed paths, relative to the repository root.")
    kind: Literal["review"] = "review"
    pr: int | None = Field(default=None, ge=1, description="Pull request number, once it is open.")
    summary: str | None = Field(default=None, max_length=300, description="One line on what the change does.")
    codeowners: str | None = Field(default=None, max_length=200_000, description="Text of the repository's CODEOWNERS file, if it has one.")
    policy: str | None = Field(default=None, max_length=20_000, description="Text of .relay/policy.toml, if the repository has one.")
    authors: dict[str, int] = Field(default_factory=dict, description="Recent authors of the changed paths: git author email -> number of commits.")
    limit: int = Field(default=3, ge=1, le=10)

class NeedsReview(BaseModel):
    value: bool
    reason: str

class ReviewerCandidate(BaseModel):
    user: str
    github_login: str | None
    score: float
    reasons: list[str]

class SuggestOutput(ToolOutput):
    suggestion_id: str | None          # None when the policy turns suggestions off
    needs_review: NeedsReview
    candidates: list[ReviewerCandidate]
    unmapped: list[str]
    request_via: Literal["github", "chat"]

class ResolveSuggestionInput(ToolInput):
    suggestion_id: str
    outcome: Literal["accepted", "changed", "declined"]
    chosen: str | None = Field(default=None, description="User id of the person picked. Required for 'changed'; defaults to the top candidate for 'accepted'.")
    reason: Literal["wrong_person", "no_review_needed", "later", "other"] | None = Field(default=None, description="Why it was declined. Required for 'declined'.")

class ResolveSuggestionOutput(ToolOutput):
    event_id: str
    status: str
```

`ToolSpec`s, appended to `TOOLS`:

| name | read_only | action_type | positional | description |
|---|---|---|---|---|
| `suggest` | `False` | `relay.suggest` | `("repo",)` | `Ask who should hear about a change. kind=review ranks possible reviewers for a pull request, with reasons. Nothing is sent to anyone.` |
| `resolve_suggestion` | `False` | `relay.suggest` | `("suggestion_id", "outcome")` | `Record what your human did with a suggestion: accepted, changed (picked someone else), or declined.` |

`suggest` handler, in order:

1. `parse_policy(inp.policy)`; a `ValueError` becomes `ToolError(f"invalid .relay/policy.toml: {exc}")`.
2. If `review.mode == "off"`: return `suggestion_id=None`, `needs_review=(False, "review suggestions are off for this repository")`, empty lists. Append no event.
3. `scored_paths` = paths not matched by `review.ignore`. If empty: `needs_review=(False, "every changed file is on the ignore list")`, no candidates. Otherwise `needs_review=(True, "changed files outside the ignore list")`.
4. Owners per scored path from `owners_for(parse_codeowners(inp.codeowners or ""), path)`. Resolve those owners (not owners of rules that matched no scored path) and all `authors` keys with `resolve_identities`. Sum commits per mapped user; `total_commits` is the sum of all `authors` values.
5. `score_reviewers(...)` with `requester=ctx.user_id`, the three settings, and `suggestion_stats(session, "review")`; keep the first `inp.limit`.
6. Append `SuggestionMade` (`suggestion_id=new_id("sug")`, `thread_id` the same id, `summary` passed through `redact`), apply the projection, commit.

`resolve_suggestion` handler, each failure a `ToolError` with this message:

| Condition | Message |
|---|---|
| no `SuggestionRow` | `no such suggestion: {id}` |
| `row.requester != ctx.user_id` | `only the person who asked can resolve this suggestion` |
| `row.status != "open"` | `suggestion {id} is already resolved` |
| `outcome == "changed"` and no `chosen` | `outcome 'changed' needs chosen` |
| `outcome == "declined"` and no `reason` | `outcome 'declined' needs reason` |
| `outcome == "accepted"`, no `chosen`, no `top_candidate` | `nothing to accept: the suggestion had no candidates` |
| `chosen` is not a `users.id` | `unknown user: {chosen}` |

For `accepted` without `chosen`, use `row.top_candidate`. Then append `SuggestionResolved`, apply the projection, commit.

- [ ] **Step 1: Write the failing tests** (append to `tests/test_suggestions.py`). Call the tools over REST, as `tests/test_tool_surface.py` does: `client.post(f"{TOOLS_PREFIX}/suggest", json=..., headers=auth(team["ada"]["agent"]))`. Shared setup: grace has `github_login="grace-gh"`, linus has `email="linus@example.com"`.

```python
CODEOWNERS = "*  @ada-gh\n/src/api/  @grace-gh @relayagents/core\n"

async def test_suggest_ranks_and_records(client, team, services):
    body = {"repo": "relayagents/relay", "pr": 7, "paths": ["src/api/auth.py", "uv.lock"],
            "codeowners": CODEOWNERS, "policy": '[review]\nignore = ["*.lock"]\n',
            "authors": {"linus@example.com": 3, "stranger@example.com": 1}}
    out = (await client.post(f"{TOOLS_PREFIX}/suggest", json=body, headers=auth(team["ada"]["agent"]))).json()
    assert out["needs_review"] == {"value": True, "reason": "changed files outside the ignore list"}
    assert [(c["user"], c["github_login"], c["score"]) for c in out["candidates"]] == [
        ("grace", "grace-gh", 1.0), ("linus", None, 0.75)]
    assert out["unmapped"] == ["@relayagents/core", "stranger@example.com"]  # "@ada-gh" owns no scored path here
    assert out["request_via"] == "github"
    # one suggestion.made event with thread_id == out["suggestion_id"]

async def test_suggest_policy_off_writes_nothing(client, team, services):
    # policy '[review]\nmode = "off"\n' -> suggestion_id is None, needs_review.value False, no suggestion.made event

async def test_suggest_all_paths_ignored(client, team):
    # paths ["uv.lock"], ignore ["*.lock"] -> value False, reason "every changed file is on the ignore list", candidates []

async def test_suggest_requester_is_only_owner_and_author(client, team):
    # ada has github_login "ada-gh"; CODEOWNERS "* @ada-gh"; authors {} -> value True, candidates [], suggestion_id set

async def test_suggest_merges_one_person_under_several_identities(client, team):
    # linus also has github_login "linus-gh"; no CODEOWNERS;
    # authors {"linus@example.com": 2, "99+linus-gh@users.noreply.github.com": 2}
    # -> exactly one candidate: linus, score 1.0, reasons ["wrote 4 of the last 4 commits to these files"]

async def test_suggest_bad_policy_is_a_clean_error(client, team):
    # policy "not toml [" -> HTTP 4xx whose body contains "invalid .relay/policy.toml"

async def test_resolve_then_ranking_changes(client, team):
    # suggest (grace top) -> resolve declined/wrong_person five times across five suggestions
    # -> next suggest returns grace's score 0.5 with reason "earlier suggestions accepted 0 of 5 times"

@pytest.mark.parametrize(("who", "body", "message"), [
    ("grace", {"outcome": "accepted"}, "only the person who asked"),
    ("ada", {"outcome": "changed"}, "needs chosen"),
    ("ada", {"outcome": "declined"}, "needs reason"),
    ("ada", {"outcome": "changed", "chosen": "nobody"}, "unknown user: nobody"),
])
async def test_resolve_rejections(client, team, who, body, message): ...

async def test_resolve_twice_is_rejected_and_counts_once(client, team, services):
    # accepted, then accepted again -> second is an error containing "already resolved";
    # exactly one suggestion.resolved event; suggestion_stats == {"grace": (1, 0)}
```

- [ ] **Step 2: Run** `uv run pytest -q tests/test_suggestions.py`. Expected: FAIL with 404 on the tool route.
- [ ] **Step 3: Add the schemas, handlers, and `ToolSpec`s** as specified, with a `render` for each (`suggest`: one line per candidate, `"{score:.3f}  {user}  {'; '.join(reasons)}"`, or the `needs_review.reason` when there are none; `resolve_suggestion`: `"{status} ({event_id})"`). Add both handler names to `handlers.__all__`.
- [ ] **Step 4: Policy and hints.** Add `"relay.suggest": "auto"` to `DEFAULT_POLICY` and the row `` | `relay.suggest` | auto | events only; nothing is sent to anyone | `` to `docs/permissions.md`. In `tools/mcp.py`, add `"relay.suggest"` to the tuple that keeps `open_world_hint` false.
- [ ] **Step 5: Surface docs.** Add both names to `EXPECTED` in `tests/test_tool_surface.py`; add rows to the README tool table (`` `suggest <repo> --paths ...` `` and `` `resolve_suggestion <id> <outcome>` ``), to the tool list in `docs/agent-contract.md`, and to the SKILL tools table:

```markdown
| `suggest` | ask who should review a pull request you opened (below) |
| `resolve_suggestion` | record what your human did with a suggestion |
```

- [ ] **Step 6: Run** `uv run pytest -q`. Expected: PASS, including `test_tool_surface.py` and `test_docs.py`.
- [ ] **Step 7: Check the CLI by hand:** `uv run relay suggest --help` shows `--paths`, `--codeowners`, `--policy`, and `--authors` described as a JSON object.
- [ ] **Step 8: Commit** `feat(tools): suggest and resolve_suggestion`.

---

### Task 7: Agent behavior, the review-request permission, and docs

**Files:**
- Modify: `src/relayagents/agent_plugin/skills/relay/SKILL.md`
- Modify: `src/relayagents/core/permissions.py`, `docs/permissions.md`
- Create: `docs/suggestions.md`
- Modify: `docs/roadmap.md`

**Interfaces:**
- Consumes: the two tools (Task 6).

- [ ] **Step 1: Add the policy key.** `"github.pr.request_review": "approve"` in `DEFAULT_POLICY` (GitHub block) and the row `` | `github.pr.request_review` | approve | | `` in `docs/permissions.md`.
- [ ] **Step 2: Run** `uv run pytest -q tests/test_docs.py`. Expected: FAIL in `test_agent_skill_approval_keys_match_policy` (the skill does not list the new key yet).
- [ ] **Step 3: Edit `SKILL.md`.** Add `` `github.pr.request_review` `` to the `action_type` list in the Approvals section. Insert the section below **before** the `## Approvals` heading. The test reads every backticked dotted name after that heading as a policy key, so a file name such as `policy.toml` placed after it would fail the test.

```markdown
## Suggest a reviewer

After you open a pull request that is not a draft, or when your human asks who should review:

1. Stop, and say nothing, if `.relay/policy.toml` sets review `mode = "off"`, or if
   `gh pr view --json reviewRequests` already lists a reviewer. The team's own process has
   answered.
2. Otherwise call `suggest` with the repository, the pull request number, the changed paths
   (`git diff --name-only <base>...HEAD`), a one-line summary, the text of the CODEOWNERS file
   (`.github/CODEOWNERS`, then `CODEOWNERS`, then `docs/CODEOWNERS`) and of `.relay/policy.toml`
   when they exist, and `authors`: for the changed paths, each author email from
   `git log --since=90.days --format=%ae -- <paths>` with its number of commits.
3. If `needs_review.value` is false, say nothing. If there are no candidates, tell your human
   Relay found nobody to suggest.
4. Otherwise tell your human the top candidate and the reasons, draft the request, and ask.
   Never send it without their answer. A yes in this session is their approval: when
   `request_via` is `github`, run `gh pr edit --add-reviewer <github_login>`; when it is `chat`,
   use `ask`.
5. Call `resolve_suggestion` with what they did: `accepted`, `changed` with the person they
   picked, or `declined` with the reason.
```

- [ ] **Step 4: Write `docs/suggestions.md`:** what the feature does in three sentences, the request and reply shape, the scoring formula and the three settings from Task 5, the counting rule from Task 2, and the full `.relay/policy.toml` reference with defaults (`[review] mode, request_via, ignore`; `[overlap] mode, ignore`, marked "not used yet"). State that scores rank candidates and are not probabilities.
- [ ] **Step 5: Update `docs/roadmap.md`:** under "Next, in order", add an entry for the watcher changes and overlap detection from ADR-0014 decisions 6 and 7, noting they follow the watcher in ADR-0011.
- [ ] **Step 6: Run** `uv run pytest -q` and `uv run ruff check src tests && uv run ruff format --check src tests`. Expected: PASS; the skill's front matter is unchanged and still under 1024 characters.
- [ ] **Step 7: Commit** `feat(agent): the relay skill suggests a reviewer after opening a pull request`.

---

## Later plans

Each needs its own plan, written once its base exists:

1. **Pull-request watcher** (ADR-0011 decision 5, with ADR-0014 decision 6: changed paths, `pr.updated`, drafts tracked for overlap). Write it after PR #43 merges, because #43 moves standups into the workers and the watcher adds branches to that code.
2. **Overlap detection** (ADR-0014 decision 7): `overlap.detected`, one direct message per author per pair, the `[overlap]` policy section, and authors of overlapping open pull requests as a third candidate source in `score_reviewers`. Needs the watcher.
3. **Verified GitHub identity** is tracked in #27 (teams with repositories and GitHub sign-in). Until then, mapping depends on `users.github_login` and `users.email` being filled in by hand.
