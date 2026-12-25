# Roadmap

Where Relay is and what comes next, in order. Each item is small enough for one PR unless noted.
Update this file when you finish or reprioritize something; it is the handoff between contributors.

## Done (through October 2026)

- Event schema, tool surface (MCP, CLI, REST from one registry), FastAPI API with per-user tokens,
  A2A broker, approvals in Slack, extraction (deterministic and LLM), PM dispatch, standups and
  digest, compose stack, docs and ADRs. Three self-review rounds; security hardening (PR #2).
- No graph by default; topic reuse and supersedes detection live in the extractor (ADR-0005).
- Positioning against Slackbot, Claude Tag, and Codex in Slack (ADR-0009). Claude Tag is not
  worth integrating for the lab right now; the laptop coding agent is the path.
- October 2026: no per-user remote agent; Relay routes items and asks to people in Slack; standups
  scheduled by the workers; add-user mints the human token only (ADR-0011, supersedes ADR-0004).

## Next, in order

1. **Pull-request watcher** (ADR-0011, decision 5). Workers poll the team's repositories with a
   read-only token, one poll per repository at a time, and record `pr.opened`, `pr.merged`, and
   `pr.closed` with the PR's author as actor, starting from current state with no backfill. The
   same PR adds a `pr.*` branch to the standup `gather()` (merged under Done, opened under Doing)
   and counts merges in the digest. Nothing is posted to Slack. Polling only; a webhook
   accelerator needs a public URL.
2. **Cheaper or local models for the non-coding work** (#25). Extraction and embeddings do not need
   a frontier model; standups and digests make no model calls. Both already accept an
   OpenAI-compatible endpoint via `OPENAI_BASE_URL` (vLLM, Ollama) or a cheap API tier. The one
   code change: make the embedding dimension configurable (currently fixed at 1536 in
   `core/models.py`) with a migration, since local embedding models are often 768 or 1024.
   Add `docs/models.md`: which model where, and how to point at a local server.
3. **First real boot** (#26) on a lab machine (Tailscale-only is fine while Google Workspace is
   deferred) or a small VPS. Run `scripts/bootstrap.sh`, upload `fixtures/transcript_sample.json`,
   watch the summary land in Slack, add one teammate and connect their coding agent in one project.
   Expect the `workspace-mcp` env vars to need fixes. Then tag `v0.1.0` so the release workflow
   publishes images.
4. **Team concept (ADR first)** (#27). A `team` is a Slack channel plus, optionally, a calendar;
   users belong to teams; events, meetings, and digests carry a nullable `team_id`; the per-team
   channel replaces the single `SLACK_TEAM_CHANNEL`. Setup must stay at three actions: invite the
   bot to a channel, share a calendar, add members. Slack is a surface, not a source of record
   (ADR-0009).
5. **Calendar-driven meetings** (#28). A bot user with its own Google grant in `workspace-mcp` reads
   the team calendar, creates the meeting record ahead of time with attendees mapped by email, posts
   the link to the channel, and after the meeting pulls the transcript or recording into ingest.
   Creating a meeting link is a write and goes through the requester's grant and an approval.
6. **Vendor meeting notes as an ingest source** (#29). Gemini Meet notes (and Slackbot recaps where
   a team has Business+) enter the same extraction path as a transcript.
7. **Overlapping pull requests** ([ADR-0014](adr/0014-communication-suggestions.md), decisions 6
   and 7). Reviewer suggestions shipped first because the agent can supply everything they need
   ([suggestions.md](suggestions.md)). Overlap needs Relay to see open pull requests, so it
   follows the watcher in ADR-0011: the watcher records each pull request's changed paths and
   tracks drafts, a worker compares paths across open pull requests by different authors, and each
   author gets one direct message per overlapping pair. Authors of overlapping pull requests then
   become a third source of candidates, for a review and for "who knows about this", which shipped
   with topics, code owners, and recent authors only ([ADR-0015](adr/0015-who-to-ask.md),
   decision 6). Learning from what people do with a suggestion is deferred until people use them
   (ADR-0014).

## Known gaps, accepted for now

- The outerloop advisory reviewer (`.github/workflows/review.yml`) uses the `OPENAI_REVIEWER_KEY`
  repository secret (set 2026-09-09).

- `ask.thread_id` is caller-chosen (#31); `report --close-item` can close a teammate's item
  (attributed) (#32).
- The compose stack has run end to end only once, on a laptop (November 2026: localhost, CPU
  ingest, no Slack or model keys): bootstrap, login, a transcript upload, and a recording through
  WhisperX into events. CI validates `docker compose config` and builds the `relay` and CPU
  `relay-ingest` images (the latter checked against `uv.lock`, #38). The sandbox and CUDA ingest
  images are built only at release (#33). `relay-ingest` is linux/amd64 only until torch moves past
  2.8 (torchcodec 0.7 has no Linux arm64 wheel).
- The sandbox's npm CLIs are unpinned until we have versions we tested (#26).
- `relay-sandbox` has nothing that starts it since ADR-0011. Decide whether a future runner needs
  it or remove it.

## Deferred (ADR-0011 says why)

- **Notifications to agents.** An agent that is not running cannot be notified, and no
  agent-agnostic push exists yet. Pending asks reach the person in Slack and are answered in their
  next session. Revisit when a harness-agnostic path appears or a concrete workload waits on one.
- **Running or babysitting experiments.** A Slurm cluster behind an interactive 2FA login, often
  only over a VPN, with per-account quotas, cannot be reached from the node, and one shared cluster
  agent is not workable. How a subagent reaches it is an open question in ADR-0011; a per-person
  resident Slurm job that polls Relay outbound (option F in #40) is one candidate.
- **GitHub webhook** as an accelerator for the PR watcher; needs a public URL (Tailscale Funnel, a
  tunnel, or a VPS).

## Parked

- Claude Tag connector (mechanics recorded in ADR-0009 if wanted).
- Discord `ChatApp` connector, if the lab moves; one connector behind the existing protocol.
- Knowledge graph (opt-in `graphiti-kuzu`; prefer FalkorDB Lite if ever enabled).

