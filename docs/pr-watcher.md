# Watch GitHub pull requests

Relay can notice that two people are changing the same files before either change merges, and tell
both in Slack. It is a heads-up about shared files, not a prediction of a merge conflict. The same
watcher puts pull requests in standups and digests. It only reads from GitHub.

## Turn it on

1. Choose the repositories. Pull request titles, authors and file names, drafts included, become
   visible to **everyone on this Relay node**: Relay has no access groups per repository.
2. Create a fine-grained GitHub token for those repositories with read access to **Pull requests**
   and **Contents** (for the policy file). Do not reuse a token that somebody's agent uses.
3. Set these in the node's `.env`. An empty list turns the watcher off.

   ```dotenv
   RELAY_GITHUB_REPOSITORIES=org/project,org/library
   RELAY_GITHUB_WATCH_TOKEN=<read-only token>
   RELAY_GITHUB_INTERVAL_MINUTES=5
   ```

4. Run `docker compose up -d --build relay-api relay-workers`. The API applies the migrations.
   Compose gives the token to `relay-workers` only.
5. Each author runs `relay me --github-login octocat --slack-user-id U123456`. Case does not
   matter. A login that two members claim belongs to nobody. The node needs the Slack bot for DMs.

## Tune it per repository

Commit `.relay/policy.toml` on the **default branch**. Every key is optional.

```toml
[overlap]
mode = "dm"               # "off" stops overlap detection and its messages
ignore = ["generated/"]   # replaces the default list below; [] ignores nothing
```

Files that match `ignore` never count as shared. The patterns are CODEOWNERS patterns. A renamed
file counts under its old name too. Without an
`ignore` list Relay leaves out lockfiles:

- `*.lock` (uv, Poetry, Cargo, Yarn, Bundler, Composer, Bun, CocoaPods, Nix and others)
- `package-lock.json`, `npm-shrinkwrap.json`, `pnpm-lock.yaml`, `bun.lockb`
- `pylock.toml`, `conda-lock.yml`
- `go.sum`, `go.work.sum`
- `gradle.lockfile`, `packages.lock.json`, `Package.resolved`, `Cartfile.resolved`
- `cabal.project.freeze`, `.terraform.lock.hcl`

To keep these and add your own, list both. The `[review]` section is separate and ignores nothing
by default ([suggestions](suggestions.md)).

## What to expect

- **The first poll is silent.** It records what is open. Pairs that already share files are not
  announced, but a new pull request can overlap with an old one.
- **One message per author per poll and repository**, with every new overlap of theirs. It shows
  up to five pairs and three files each, and says how many more there are.
- **A pair is announced once**, even if the two drift apart and overlap again. The overlap is
  saved first and the messages follow, so a crash or a failed call can lose a message but never
  repeats one. Replaying the event log sends nothing.
- **Standups and digests.** A pull request that is ready for review appears under Doing for its
  author, a merged one under Done and in the digest's Shipped section. Drafts count for overlap
  only. Closing without merging removes it from Doing. Bots are skipped.
- **Whose pull request it is** is looked up when the standup, digest or message is written. The
  event log holds the GitHub login, with `relay.github` as the actor, because logins are typed in
  by each member and nothing verifies them yet (#27). Correcting a login corrects what is shown.
- **Not in `recall`.** Anyone can open a pull request on a public repository, so what the watcher
  records is not searchable. A title does become searchable once a standup or digest quotes it:
  that takes a merge, or an author who is a member. The `events` tool lists the raw events.
- **Polling sees snapshots.** A change that is made and undone between two polls is missed.

## When something fails

| Log line | What happens |
|---|---|
| `watcher.missing_token` | No token, or one with characters no token has. Nothing is polled. |
| `watcher.bad_repository` | The entry is not `owner/name`. The others are polled. |
| `watcher.rate_limited` | GitHub's limit belongs to the token, so every repository pauses for as long as GitHub asks: at least a minute, longer if it happens again, at most an hour. |
| `watcher.invalid_policy` | The policy file is broken. Pull requests are still recorded; overlaps are not looked for until it is fixed, and those that began in between are not announced later. |
| `watcher.overlap_skipped` | The ignore patterns were too slow to match. As above, for this poll. |
| `watcher.files_unreadable` | GitHub would not list one pull request's files, which happens for very large ones. Relay keeps the files it knew and tries again when the pull request changes. |
| `watcher.dm_failed` | One message was not delivered and is not repeated. |

Any other GitHub error, such as a missing permission or a renamed repository, fails that
repository's poll and leaves the others alone. The job runs again a minute later and continues
from the last successful poll. A closed pull request keeps the files from when it was open, and
GitHub lists at most 3,000 files per pull request.

Why it works this way: [ADR-0011](adr/0011-session-agents-and-pr-watcher.md) and
[ADR-0014](adr/0014-communication-suggestions.md).
