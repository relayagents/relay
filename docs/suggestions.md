# Suggestions

A coding agent knows the code in front of it well and the team not at all. `suggest` lets it ask
Relay who to involve. Relay answers with ranked teammates and the reasons for each; it sends
nothing to anyone, and the person decides. There are two kinds:

- `kind = "review"`, the default: who should review a pull request
  ([ADR-0014](adr/0014-communication-suggestions.md)). Most of this page is about it.
- `kind = "contact"`: who knows about something ([ADR-0015](adr/0015-who-to-ask.md)). See
  [Who to ask](#who-to-ask).

Relay does not learn from what people do with a suggestion yet. Overlapping pull requests, and the
watcher they need, come next ([roadmap](roadmap.md)).

## The flow

1. The agent opens a pull request. If the repository's policy turns suggestions off, or GitHub
   already requested a reviewer (it requests code owners by itself), the agent stops there.
2. The agent calls `suggest` with what it can see locally.
3. Relay replies with whether a review is needed and who it would ask, best first.
4. The agent tells its human, drafts the request, and asks. Nothing goes out without a yes.

Relay runs no model for any of this. The agent already understands the change it wrote; Relay adds
what the agent cannot see, which is the team.

## What the agent sends

| Field | What it is |
|---|---|
| `repo` | `owner/name` |
| `paths` | changed paths, relative to the repository root (up to 500, and 200000 characters in total) |
| `pr` | the pull request number, once it is open |
| `pr_author` | the GitHub login of its author, who is never suggested, and neither is the person asking |
| `summary` | one line on what the change does |
| `codeowners` | the text of the base branch's CODEOWNERS file, if there is one |
| `policy` | the text of the base branch's `.relay/policy.toml`, if there is one |
| `authors` | recent authors of the changed paths: git author email → number of commits (up to 500) |
| `limit` | how many candidates to return (default 3) |

Relay matches CODEOWNERS patterns itself, in GitHub's dialect, so every agent gets the same owners
for the same file: the last matching pattern wins, and a pattern with no owners clears ownership.

## What Relay replies

```json
{
  "event_id": "evt_01J...",
  "needs_review": {"value": true, "reason": "changed files outside the ignore list"},
  "candidates": [
    {"user": "grace", "github_login": "grace-gh", "score": 1.1,
     "reasons": ["code owner of 2 of 4 changed files",
                 "wrote 12 of the last 20 commits to these files"]}
  ],
  "unmapped": ["@relayagents/core"],
  "request_via": "github"
}
```

- **`needs_review`** is a rule, not a guess: false when the policy says `off` or when every
  changed file is on the ignore list, true otherwise.
- **`score` ranks candidates against each other. It is not a probability.**
- **`unmapped`** lists owners and authors Relay could not tie to exactly one member. A team handle
  (`@org/team`) is always unmapped, and so is a login or email that two members share. Relay
  never guesses who someone is. When every changed file is ignored nothing is ranked, so the
  list is empty.
- **`github_login`** is `null` for a member Relay matched by email only. A review request on
  GitHub needs the login, so the agent must ask rather than guess it. It is also `null` when
  two members claim the login, or when the stored value is not one GitHub could have issued: agents
  put it in a `gh` command.
- **`event_id`** is the `suggestion.made` event that records the inputs and the ranking. It is
  `null` when the policy turns suggestions off, because no suggestion is recorded then. The call
  still appears in the audit trail, like every state-changing tool call.

## How candidates are ranked

A candidate is anyone who owns a changed file or wrote recent commits to one, except the person
asking. For each:

```
ownership   = files they own / changed files
familiarity = their commits / all commits in `authors`
score       = 1.0 × ownership + 1.0 × familiarity
```

Files on the ignore list are left out of the count. A person who appears more than once, say by
login and by email, is one candidate: each file counts once, and their commits are added up. The
two weights are constants in `src/relayagents/core/suggestions.py`.

## Who to ask

When a person is stuck, their agent first looks for the answer with `recall`. If it is not there,
the agent calls `suggest` with `kind = "contact"`:

```json
{"kind": "contact", "summary": "why the ingest queue drops long recordings",
 "topics": ["ingest queue", "long recordings"]}
```

or, from a terminal, `relay suggest --kind contact --topics "ingest queue" --topics "long recordings"`.

- **`topics`** are up to five short topics of up to 80 characters each. An event matches a topic
  when it contains every word of it; a word also matches inside a longer one, and only a topic's
  first six words count. Words shorter than three letters are skipped, and a topic with no longer
  word is refused.
- **`paths`**, with `codeowners` and `authors` as for a review, when the question is about code.
  `repo` is optional. At least one topic or one path is needed.
- `pr` and `policy` belong to a review and are refused here, as `topics` is for a review.

The reply has the same shape, with `needs_review` and `request_via` set to `null`:

```json
{
  "event_id": "evt_01K...",
  "needs_review": null,
  "candidates": [
    {"user": "grace", "github_login": "grace-gh", "score": 0.5,
     "reasons": ["reported \"Moved ingest to its own queue\" (2026-11-03, evt_01J...)"]}
  ],
  "unmapped": [],
  "request_via": null
}
```

These events count as evidence, each for a person Relay knows:

| Event that matches a topic | Who it points to |
|---|---|
| `decision.made` | whoever published it, if they named themselves in `decided_by`; nobody for a meeting's decision, which is the team's |
| `action_item.created`, `.updated`, `.closed` | whoever the item is assigned to now, dated by the item's last change |
| `report.posted` | the person who wrote it, also when their agent did |
| `question.answered` | the person who answered, also when their agent did |
| `question.opened` | everyone who answered it, also with their agent's final reply to `ask` |

```
topics = (topics with evidence from the last 90 days + ½ × topics with only older evidence)
         / topics asked about
score  = 1.0 × ownership + 1.0 × familiarity + 1.0 × topics
```

Only a person's newest evidence on a topic counts, so ten reports weigh as much as one. Equal
scores go to whoever has the newest evidence. For each topic Relay reads up to 200 matching
events, each author's newest first, so a busy teammate does not hide the others. Items that came
out of meetings all have the same author, Relay itself, so on a very common topic the oldest of
them can be left out. Reasons quote the first 100 characters of an event, or the title of the item
it is about, on one line and with token-shaped text masked. An answer found by its question is
quoted with the question, because it may say "no idea". An event is quoted whatever its
`visibility`, as in `recall`: both values are open to the whole team.

## What Relay records

Each answer is one `suggestion.made` event: what was asked, who was suggested, and why. For a
contact that includes the topics and, for each candidate, the ids of the events cited. It is the
history a later version needs to learn from outcomes. It stays out of `recall`, because it is
bookkeeping and not something the team decided or did.

The audit record of a `suggest` call (`tool.called`) keeps the size and SHA-256 of the CODEOWNERS
and policy text, not the text, and the number of authors, not their addresses. The authors that
explain a ranking are stored on `suggestion.made`.

## `.relay/policy.toml`

A repository tunes or switches off suggestions with a file it commits and reviews like any other.
Every key is optional; these are the defaults.

```toml
[review]
mode = "suggest"        # "off" stops review suggestions for this repository
request_via = "github"  # or "chat": where a review request should go
ignore = []             # patterns for files that never need a reviewer, e.g. ["*.lock", "docs/"]
```

`ignore` patterns use the CODEOWNERS dialect. An unknown key or value is an error, not a default:
a misspelled `mode` must not leave suggestions switched on.

## What to keep in mind

- **The inputs are the agent's word.** Relay reads nothing from GitHub here. The paths, the
  CODEOWNERS text, and the authors are whatever the calling agent sent.
- **Identity is self-declared.** A member is matched by the GitHub login and email on their Relay
  user, which each person sets and nothing verifies yet (#27), and git author emails can be
  forged. That is good enough to rank a suggestion a person will read. It is not proof of who
  someone is, and nothing else in Relay should treat it as one. One consequence: a login two
  members claim maps to nobody, so a member can hide a teammate from suggestions by claiming
  their login (unless the teammate is also matched by email). The change needs their own human
  token and is logged as `user.updated`. Verified logins are part of #27.
- **Recent commits are counted as the agent counted them.** If the agent runs `git log` over
  every changed path, commits to ignored files are in the totals too.
- **Limits.** All paths together are at most 200000 characters, and each at most 1024. CODEOWNERS
  text is at most 200000 characters (GitHub itself allows 3 MB), a policy file at most 20000, and
  a pattern at most 512; a CODEOWNERS line with a longer pattern is skipped. One CODEOWNERS rule
  counts its first 100 owners, and an owner longer than 320 characters is ignored. One call may
  ask for at most 1000000 pattern matches, counted as (CODEOWNERS rules + ignore patterns) ×
  changed files, and past that Relay says how many paths to send instead. Matching also stops
  after two seconds of CPU time, which only a file written to be slow should reach.
- **Paths.** `git diff --name-only` output passed as one string, a path per line, is split into
  paths. A name git printed in quotes with escapes (it does that for non-ASCII names) is read as
  git wrote it. A path given twice counts once.
