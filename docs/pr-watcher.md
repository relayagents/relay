# Watch GitHub pull requests

Relay can notice two people editing the same files before they merge. Each author gets one
Slack DM naming the other PR and the shared paths. This is a heads-up about shared files, not
a prediction of a merge conflict. The watcher also supplies PR activity for standups, digests
and [reviewer suggestions](suggestions.md). It never requests reviews or writes to GitHub.

## Enable on a node

1. Choose repositories whose PR titles, authors and file names can be shared with **everyone on
   this Relay node**. They enter the team event log, including drafts. Relay has no repository
   access groups. GitHub logins are self-declared, so use this only within a trusted team.
2. Create a fine-grained GitHub token scoped to the selected repositories. Give it read access
   to **Pull requests** and **Contents** (for the policy file). Keep this separate from personal
   tokens used by agents. Give the token only to `relay-workers`.
3. Set the following in the node's local `.env`. Leave the repository list empty to disable polling.

   ```dotenv
   RELAY_GITHUB_REPOSITORIES=org/project,org/library
   RELAY_GITHUB_WATCH_TOKEN=<read-only token>
   RELAY_GITHUB_INTERVAL_MINUTES=5
   ```

4. Apply migrations through `0005_pr_watcher` and restart with the updated API and worker.
   Compose passes these three values only to the worker. With a source checkout, run
   `docker compose up -d --build relay-api relay-workers`. The API entrypoint runs migrations.
5. Have each author bind their accounts with
   `relay me --github-login octocat --slack-user-id U123456`. Matching ignores case and
   requires one unique GitHub login. Unmapped authors appear as `relay.github` in events, with
   their login in the payload. Relay skips bot authors. Slack DMs require the node's Slack bot.

## Tune notifications

Commit `.relay/policy.toml` on the **default branch**. Without the file, DMs are enabled for
watched repositories and the ignore list is empty. Add the patterns that match your project's
lockfiles and generated output.

```toml
[overlap]
mode = "dm" # "off" disables overlap events and messages
ignore = ["*.lock", "package-lock.json", "generated/", "**/*.generated.ts"]
```

Patterns use Relay's CODEOWNERS matcher. The `[review]` section independently controls reviewer
suggestions. The watcher reads policy from GitHub on every poll, never from a PR branch. An
invalid policy or failed read aborts the poll without advancing its cursor. Fix the file or
token and the next poll resumes. If no token is configured, workers log `watcher.missing_token`.

## What to expect

- The first successful poll stores open PRs as a silent baseline. No messages or events. A new
  PR can overlap a baseline PR. Existing pairs don't generate a burst of DMs at startup.
- Every minute workers queue due repositories under one job ID per repository. Later polls
  read changed PRs in descending update order, including the previous minute again to cover
  timestamp boundaries. Each poll commits events, projections, pending messages and the cursor
  together. Polls observe snapshots and can miss intermediate changes between observations.
- A new ready PR appears under Doing in its author's standup. A merged PR appears under Done
  and in the digest's Shipped section. Closing without merging removes it from Doing. Drafts
  participate in overlap detection and stay out of standups and digests. A draft becoming ready
  counts as an opening. Standup lines cite their events.
- Relay compares paths in the same repository across different authors. A pair is recorded
  once, even if the PRs later diverge and overlap again. Each DM shows up to ten paths.
  GitHub's [list files endpoint](https://docs.github.com/en/rest/pulls/pulls#list-pull-requests-files)
  returns at most 3,000 files per PR. Files beyond that limit cannot contribute.
- After a worker interruption, the next successful poll checks unattempted notifications
  against current PRs, identity mappings and policy. Relay claims each recipient before
  calling Slack. A crash after claiming, missing Slack configuration, or a failed call can
  lose that DM. Relay logs call failures as `watcher.dm_failed` and avoids retrying a potentially
  delivered message. Rebuilding projections never sends messages.
- Reviewer ranking ignores watcher data after three missed poll intervals. Removing a repository
  stops polling but retains history and the cursor. Re-enabling it resumes from that cursor.

See [ADR-0011](adr/0011-session-agents-and-pr-watcher.md) and
[ADR-0014](adr/0014-communication-suggestions.md) for the decisions behind the watcher.
