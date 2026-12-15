# Suggestions

A coding agent that opens a pull request knows the change well and the team not at all. `suggest`
lets it ask Relay who should review, and `resolve_suggestion` tells Relay what the person then
did. Relay answers with ranked teammates and the reasons for each; it sends nothing to anyone, and
the person decides. Why it works this way: [ADR-0014](adr/0014-communication-suggestions.md).

Only `kind = "review"` exists today. The optional [PR watcher](pr-watcher.md) adds authors of
overlapping pull requests to the ranking and separately alerts authors to shared files.

## The flow

1. The agent opens a pull request. If the repository's policy turns suggestions off, or GitHub
   already requested a reviewer (it requests code owners by itself), the agent stops there.
2. The agent calls `suggest` with what it can see locally.
3. Relay replies with whether a review is needed and who it would ask, best first.
4. The agent tells its human, drafts the request, and asks. Nothing goes out without a yes.
5. The agent calls `resolve_suggestion` with what the human did.

Relay runs no model for any of this. The agent already understands the change it wrote; Relay adds
what the agent cannot see, which is the team.

## What the agent sends

| Field | What it is |
|---|---|
| `repo` | `owner/name` |
| `paths` | changed paths, relative to the repository root (up to 500) |
| `pr` | the pull request number, once it is open |
| `summary` | one line on what the change does |
| `codeowners` | the text of the CODEOWNERS file, if there is one |
| `policy` | the text of `.relay/policy.toml`, if there is one |
| `authors` | recent authors of the changed paths: git author email → number of commits |
| `limit` | how many candidates to return (default 3) |

Relay matches CODEOWNERS patterns itself, in GitHub's dialect, so every agent gets the same owners
for the same file: the last matching pattern wins, and a pattern with no owners clears ownership.

## What Relay replies

```json
{
  "suggestion_id": "sug_01J...",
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
  GitHub needs the login, so the agent must ask rather than guess it.
- **`suggestion_id`** is `null` when the policy turns suggestions off. No suggestion is recorded
  then. The call still appears in the audit trail, like every state-changing tool call.

## How candidates are ranked

A candidate owns a changed file, wrote recent commits to one, or has another open PR touching
one in the same repository. The person asking is excluded. Each shared path counts once per
author, even across multiple PRs. The PR named in the request never counts toward overlap.

```
ownership   = files they own / changed files
familiarity = their commits / all commits in `authors`
overlap     = distinct shared files / changed files
factor      = (accepted + prior) / (accepted + rejected + prior)
score       = (w_ownership × ownership + w_familiarity × familiarity + w_overlap × overlap) × factor
```

Files on the ignore list are left out of the count. `factor` is 1 for someone with no history and
falls slowly, so a few declines do not bury anyone: with the default prior of 5, five suggestions
passed over and none accepted halve a score.

`accepted` and `rejected` are team totals, with one limit: each teammate's outcomes count at most
`RELAY_SUGGEST_OUTCOME_CAP` times for, and that many times against, one person. The counts are
shared by the team, so without the limit one person could bury a colleague's ranking for everyone
by declining them over and over. With the defaults, one teammate can at most halve another's score.

| Setting | Default | Meaning |
|---|---|---|
| `RELAY_SUGGEST_WEIGHT_OWNERSHIP` | `1.0` | weight of owning the changed files |
| `RELAY_SUGGEST_WEIGHT_FAMILIARITY` | `1.0` | weight of recent commits to them |
| `RELAY_SUGGEST_WEIGHT_OVERLAP` | `1.0` | weight of shared paths in open PRs, zero disables this signal |
| `RELAY_SUGGEST_OUTCOME_PRIOR` | `5.0` | higher means past outcomes matter less |
| `RELAY_SUGGEST_OUTCOME_CAP` | `5` | the most one teammate's outcomes count for or against one person |

## What Relay learns from outcomes

`resolve_suggestion` takes `accepted`, `changed` (the human picked someone else, named in
`chosen`), or `declined` with a `reason`. Only the person who asked can resolve a suggestion, and
the first answer stands.

| Outcome | Effect on later rankings |
|---|---|
| `accepted`, or `changed` | the person picked gets one accepted |
| `changed` | the top suggestion, if it was someone else, gets one rejected |
| `declined` with `wrong_person` | the top suggestion gets one rejected |
| `declined` with `no_review_needed`, `later`, or `other` | nothing changes |

Relay records what happened, whichever word the agent used: picking the top suggestion is
`accepted` and picking anyone else is `changed`. The reply says which was recorded. The person
who asked cannot be the one picked, and the person picked must be a Relay user; a reviewer from
outside the team is `declined` with `other`.

The audit record of a `suggest` call (`tool.called`) keeps the size and SHA-256 of the CODEOWNERS
and policy text, not the text, and the number of authors, not their addresses. The authors that
explain a ranking are stored on `suggestion.made`.

Suggestions and outcomes are the events `suggestion.made` and `suggestion.resolved`. The counts
live in the `suggestion_stats` projection, one row per person, kind, and requester, which
`relay replay --rebuild-projections` rebuilds from the log.

## `.relay/policy.toml`

A repository tunes or switches off suggestions with a file it commits and reviews like any other.
Every key is optional; these are the defaults.

```toml
[review]
mode = "suggest"        # "off" stops review suggestions for this repository
request_via = "github"  # or "chat": where a review request should go
ignore = []             # patterns for files that never need a reviewer, e.g. ["*.lock", "docs/"]

[overlap]               # watcher reads the default branch
mode = "dm"             # or "off"
ignore = []
```

`ignore` patterns use the CODEOWNERS dialect. An unknown key or value is an error, not a default:
a misspelled `mode` must not leave suggestions switched on.

## What to keep in mind

- **The agent supplies the change.** Only the overlap signal comes from the watcher. The paths, the
  CODEOWNERS text, and the authors are whatever the calling agent sent.
- **Identity is self-declared.** A member is matched by the GitHub login and email on their Relay
  user, which each person sets and nothing verifies yet (#27), and git author emails can be
  forged. That is good enough to rank a suggestion a person will read. It is not proof of who
  someone is, and nothing else in Relay should treat it as one. One consequence: a member who
  sets their login to a colleague's takes both of them out of every ranking, because a shared
  login maps to nobody. The change needs their own human token and is logged as `user.updated`.
- **Recent commits are counted as the agent counted them.** If the agent runs `git log` over
  every changed path, commits to ignored files are in the totals too.
- **Acceptance counts are shared by the team.** A member's outcomes move a teammate's ranking for
  everyone, up to the cap above. Each one is an attributed event in the log, so it can be audited
  and replayed.
- **Limits.** CODEOWNERS text is at most 200000 characters (GitHub itself allows 3 MB), a policy
  file at most 20000, and a pattern at most 512; a CODEOWNERS line with a longer pattern is
  skipped. One call may ask for at most 1000000 pattern matches, counted as (CODEOWNERS rules +
  ignore patterns) × changed files, and past that Relay says how many paths to send instead.
  Matching also stops after two seconds of CPU time, which only a file written to be slow
  should reach.
- **Paths.** `git diff --name-only` output passed as one string, a path per line, is split into
  paths. A name git printed in quotes with escapes (it does that for non-ASCII names) is read as
  git wrote it. A path given twice counts once.
