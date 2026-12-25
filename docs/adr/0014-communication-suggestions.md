# ADR-0014: Relay suggests who should hear about a change; first, reviewers and overlapping pull requests

**Status:** accepted · 2026-12-06 · extends the watcher in [ADR-0011](0011-session-agents-and-pr-watcher.md)

## Context

Engineers coordinate all day: they ask for a review, warn a teammate that two changes touch the
same code, announce a milestone, or say they are blocked. A coding agent that finishes a change
knows the change well and the team not at all. Relay knows the team: its members and, once the
watcher lands (ADR-0011), their open pull requests.

Five constraints shape this.

1. **Relay makes no model calls on a user's behalf** (ADR-0002). The agent already understands the
   change it wrote, so Relay does not need to read it again with a model.
2. **A person decides every message to another person.** Relay suggests; the person's own agent
   drafts; nothing is sent without that person's approval.
3. **An agent that is not running cannot be notified** (ADR-0011), and interrupting a running
   session is unwelcome. What Relay notices on its own goes to the person in the team's chat app.
4. **Teams already have review habits.** Some open hundreds of pull requests a day and want a
   human on few of them; some assign reviewers with CODEOWNERS or a bot. Relay must stay out of the
   way of a process that already works.
5. **Members belong to a node, not a repository.** `add-user` creates a user with a Slack id and a
   GitHub login; nothing links a user to a repository until the team concept lands (#27).

## Decision

1. **A `suggest` tool that the agent calls; Relay never starts a review conversation.** One tool in
   the registry, with a `kind`. This ADR defines `kind="review"`; later kinds (blocked, milestone,
   collaborators) reuse the same request and event. The agent sends what it can see locally: the
   repository, the pull request and its author, the changed paths, a one-line summary, the text of
   the CODEOWNERS and policy files, and the recent authors of the changed paths from `git log`. Relay matches
   CODEOWNERS patterns itself (the last matching pattern wins), so every agent gets the same
   answer.
2. **The reply separates "is a review needed" from "who".**
   `{event_id, needs_review: {value, reason}, candidates: [{user, github_login, score, reasons}],
   unmapped, request_via}`.
   Scores rank candidates; they are not probabilities. Every candidate carries its reasons in plain
   words, so the person can see why a name came up.
3. **Skip Relay when the team's own process already answered.** The skill tells the agent to check
   first whether the pull request already has requested reviewers (GitHub requests code owners by
   itself) and whether the repository's policy says `off`. In both cases the agent makes no call
   and says nothing.
4. **Scoring is deterministic code in Relay.** Candidates are the code owners of the changed paths
   and the recent authors of those paths, each mapped to a Relay user by GitHub login or email,
   minus the author and the person asking. The authors of open pull requests that touch the same
   paths could join them now that decision 6 is built; that is left for later. People who cannot be
   mapped are returned in `unmapped`, never guessed. A
   candidate's score is a weighted sum of ownership and familiarity (their recent share of commits
   on the changed paths). The weights are constants beside the scoring code, not settings: nobody
   has evidence yet for other values. `needs_review` is a rule: the repository policy, and whether
   every changed path is on the ignore list.
5. **A suggestion is an event.** `suggestion.made` records the kind, the inputs that explain the
   ranking, and the ranked candidates. Its actor is whoever asked. It is the history a later
   outcome step needs. It is bookkeeping, not team memory, so it stays out of `recall`, and no
   projection reads it yet.
6. **The watcher records changed paths, and sees drafts for overlap only.** `pr.opened` carries the
   changed paths, and a new `pr.updated` event is written when that set changes. Draft pull
   requests are tracked for overlap and still left out of standups and digests.
7. **Overlap is noticed by Relay and sent to people, once.** After each poll a worker compares the
   changed paths of open pull requests by different authors. A new pair writes `overlap.detected`.
   Each author then gets one direct message through `ChatApp` per poll, naming all their new pairs
   and the shared files, so that one wide change is one message and not one per pull request.
   Ignored paths never count; that is lockfiles unless the repository lists its own. The same pair
   is not announced twice. The events are saved before the messages go out, and a message that
   fails is not repeated: a lost heads-up costs less than a repeated one.
8. **Policy lives in the repository**, in `.relay/policy.toml`: review suggestions `off` or
   `suggest`, ignore globs, and whether a review request goes out on GitHub or in chat. The agent
   reads it locally. Decision 7 adds a switch for overlap messages (`off` or `dm`), which the
   watcher reads from the default branch with its read-only token. Requesting a reviewer on GitHub
   is a new approval-gated action under the user's own token (`github.pr.request_review`).

**Deferred: learning from outcomes.** The first version records what Relay suggested, not what the
person then did. Recording that (accepted, picked someone else, declined and why), and scaling a
candidate's score by it, come back once people use suggestions and ranking problems show up. Until
then there is nothing to tune against. When they do, the counts are shared by the team, so one
person's answers may count only up to a cap for or against a colleague.

Not in this step either: embeddings, member profiles, a backfill of repository history, a trained
model, and a GitHub App.

## Open questions

- **Mapping git authors to members.** `users.email` and GitHub's `noreply` address cover most
  commits. Whether a member may bind extra emails is undecided.
- **Who is on which repository.** Until the team concept lands (#27, which now adds repositories
  and GitHub sign-in to a team), every mapped member of the node is a possible candidate.
- **Reviewer load.** Counting the reviews a person already owes needs the review events ADR-0011
  deferred. Those events would also say who actually reviewed each pull request, which is a better
  training label than accept or decline.

## Alternatives

- **Embed members and pull requests into one vector space and search by similarity.** Two changes
  that both "update the UI" look alike to an embedding and differ exactly by file path; one vector
  per person blurs someone who works in two areas; and a similarity score cannot say why a person
  was picked. Kept for later kinds where the match is by topic rather than by file.
- **Resolve everything in the agent, with no call to Relay.** Works when CODEOWNERS answers, and
  decision 3 keeps that case local. Beyond it, an agent cannot tell which teammate a login or a
  commit email belongs to, has no view of other people's open work, and leaves no shared record.
- **Build an ownership index on the node from GitHub history.** The same answer for everyone, but
  a second copy of what `git log` already gives the agent for free.
- **Push suggestions into running agent sessions.** No reliable way to do it across harnesses
  (ADR-0011), and it interrupts work.
- **Train a classifier from the first day.** A small team would produce tens of labeled outcomes a
  month. A scored rule comes first; logged suggestions and, later, outcomes can train a model.
- **A GitHub App with webhooks instead of polling.** Webhooks need a public URL and GitHub does
  not retry failed deliveries, so the poller is needed either way. It stays the base; an App is an
  optional accelerator for nodes that have a public URL.

## Revisit if

- People use suggestions and the ranking is often wrong: build the deferred outcome step.
- Enough outcomes exist to fit a model that beats the weighted score on held-out data.
- A kind is added whose match is by topic (collaborators on related work): then embeddings.
- Overlap messages arrive too late to help: then agents publish the paths they are working on
  before a pull request exists.
- The team concept (#27) lands: candidates narrow to the repository's team.
