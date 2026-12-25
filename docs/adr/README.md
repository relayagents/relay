# Architecture decision records

| # | Decision |
|---|---|
| [0001](0001-event-log-as-truth.md) | The event log is the source of truth |
| [0002](0002-substrate-not-framework.md) | Relay is a substrate, not an agent framework |
| [0003](0003-per-tool-transport.md) | Per-tool transport: MCP, CLI, A2A via broker |
| [0004](0004-hermes-reference-agent.md) | Hermes Agent as the reference per-user agent |
| [0005](0005-team-memory-without-a-graph.md) | Team memory is the event log, projections, and pgvector; no graph by default |
| [0006](0006-workspace-mcp.md) | workspace-mcp over Google's preview MCP servers |
| [0007](0007-single-slack-app-socket-mode.md) | One Slack app via Socket Mode |
| [0008](0008-draft-by-default-standups.md) | Draft-by-default standups |
| [0009](0009-relay-under-vendor-agents.md) | Relay sits under the vendor agents (Slackbot, Claude Tag, Codex), not beside them |
| [0010](0010-coding-agents-opt-in-per-project.md) | Coding agents get Relay per project, through one skill shipped from this repo |
| [0011](0011-session-agents-and-pr-watcher.md) | Toward one hub with on-demand subagents: first, no per-user remote agent, routing to humans, and a pull-request watcher (supersedes 0004) |
| [0013](0013-team-decisions-optional-diarization.md) | A meeting's decisions belong to the team; diarization is optional |
| [0014](0014-communication-suggestions.md) | Relay suggests who should hear about a change; first, reviewers and overlapping pull requests |
| [0015](0015-who-to-ask.md) | Relay suggests who to ask, from the repository and from team memory |

Format: context, decision, alternatives, what would make us revisit.

What comes next lives in [../roadmap.md](../roadmap.md); ADRs record why, the roadmap records when.
