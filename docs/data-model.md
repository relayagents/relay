# Data model

## The event

Every fact in Relay is an append-only `Event` (`src/relayagents/core/events.py`):

| Field | Type | Notes |
|---|---|---|
| `id` | `evt_<ULID>` | time-sortable |
| `ts` | datetime (UTC) | when it happened |
| `type` | string | equals `payload.type`; on the envelope so the log can be filtered without parsing |
| `actor` | `{kind: human \| agent \| system, id}` | agents are `<user>.<harness>`; `Actor.user_id` gives the owning human |
| `source` | `meeting \| slack \| workspace \| github \| a2a \| cli \| api` | where it entered Relay |
| `visibility` | `team \| public` | Relay has no private scope by design |
| `thread_id` | string or null | meeting id, A2A context id, approval id, item id, `standup:<user>:<date>` (the user's local date), `digest:<date>` |
| `payload` | typed, discriminated on `type` | extra fields are rejected |
| `provenance` | `{segment_ids, tool_call_ids, parent_event_ids}` | how to audit where this came from |

## Event types

| Type | Payload (key fields) | Emitted by |
|---|---|---|
| `meeting.started` | `meeting_id, title, participants, started_at, recording_ref` | upload route |
| `transcript.segment` | `meeting_id, segment_id, speaker, start_s, end_s, text, confidence` | ingest / extract job |
| `decision.made` | `decision_id, statement, topic, rationale, decided_by, supersedes` | extractor |
| `action_item.created` | `item_id, title, assignee, due, details, meeting_id` | extractor, `POST /v1/events` |
| `action_item.updated` | `item_id, title?, assignee?, due?, status? (open/in_progress/blocked), note?` | agents |
| `action_item.closed` | `item_id, resolution (done/wont_do/duplicate), note, links` | `report --close-item` |
| `question.opened` | `question_id, text, asked_of, context` | extractor, `ask` |
| `question.answered` | `question_id, answer` | agents |
| `report.posted` | `text, item_id, links` | `report` (the standup source) |
| `tool.called` | `call_id, tool, transport, arguments (redacted), target` | tool runtime, for state-changing tools |
| `tool.result` | `call_id, tool, ok, summary, error, duration_ms` | tool runtime |
| `agent.message` | `task_id, from_agent, to_agent, role, text, state, surfaced_to` | A2A broker |
| `approval.requested` | `approval_id, action, action_type, requested_of, details, expires_at` | `request_approval`, standup draft |
| `approval.resolved` | `approval_id, decision (approved/denied/expired), resolved_by, edited_action, note` | Slack buttons, REST |
| `standup.posted` | `user_id, mode, done, doing, blocked, questions, cited_event_ids, channel, message_ref` | standup submit |
| `digest.posted` | `window_start, window_end, shipped, in_progress, blockers, decisions_needed, cited_event_ids, quiet` | digest worker |
| `token.issued` | `token_id, user_id, token_actor, label, expires_at, issued_via (add_user/device_flow/api/admin)` | token minting |
| `token.revoked` | `token_id, user_id, reason` | `DELETE /v1/tokens/{id}` |
| `user.updated` | `user_id, changes` | `PATCH /v1/me` (identity bindings, posting mode) |
| `agent.registered` | `agent_id, user_id, harness, push_url` | AgentCard registration |
| `pr.opened` | `repo, number, author, title, paths, draft, updated_at` (`author` is the GitHub login) | watcher, as `relay.github`; also when a draft becomes ready or a PR reopens |
| `pr.updated` | the same | watcher: a draft first seen, changed paths, or back to draft |
| `pr.closed` | the same plus `closed_at`; `paths` as last known | watcher: closed without merging |
| `pr.merged` | the same plus `closed_at` (the merge time) | watcher |
| `overlap.detected` | `repo, first, second, paths` (two PR numbers in order, and the files they share) | watcher, once per pair |
| `suggestion.made` | `kind, repo, pr, pr_author, paths, summary, needs_review, needs_review_reason, candidates, unmapped, authors` | `suggest` |

Callers may publish only `report.posted`, `question.*`, `action_item.*`, and `decision.made` through `POST /v1/events`; every other type is produced by Relay itself (ingest, extraction, broker, approvals, standups, digests, tokens, suggestions, PR watcher). `source` is set by the server.

Adding a type: add the payload class and include it in `AnyPayload`, add a sample to `tests/test_events.py`, add a row here, and (if projections care) a branch in `core/projections.py`.

## Tables

| Table | Kind | Notes |
|---|---|---|
| `events` | **truth** | `seq` bigint cursor, `id` unique, JSON `payload`/`provenance`, `text_index` for lexical search, `embedding vector(1536)` (pgvector; JSON on SQLite), GIN full-text index on Postgres |
| `action_items`, `decisions` | projection | rebuilt by `relay replay --rebuild-projections` |
| `pull_requests`, `pr_overlaps` | projection | the last recorded state of each PR, and the pairs already announced; rebuilt by `relay replay --rebuild-projections` |
| `pr_cursors` | operational | per watched repository: when watching began, the last successful poll, and PRs open since before that have not changed; replay leaves it alone |
| pgvector embeddings (`events.embedding`) | projection | rebuilt by `relay replay --rebuild-graph` |
| knowledge graph | projection, **opt-in** | `RELAY_MEMORY_BACKEND=graphiti-kuzu`; off by default (ADR-0005) |
| `users` | operational | identity, Slack/GitHub ids, timezone, `standup_mode`, `standup_time` |
| `api_tokens` | operational | hashed tokens bound to an actor; scopes; expiry; revocation |
| `device_codes` | operational | `relay login` device flow |
| `agents` | operational | A2A AgentCard registry, optional `push_url` |
| `a2a_tasks` | operational | store-and-forward inbox/outbox; messages are also events |
| `approvals` | operational | pending/approved/denied/expired, Slack message ref for updates |
| `standup_claims` | operational | one row per user per local day, inserted before a scheduled standup goes out so overlapping cron runs deliver it once |
| `meetings` | operational | status machine `queued → transcribing → extracting → done | failed`, file paths |

Migrations live in `src/relayagents/core/migrations` (Alembic, async). `relay migrate` applies them; the API container does so on start.

## Search

`recall` runs up to three legs and merges by score, deduplicated by event id: lexical search over `text_index` (in relay-api), pgvector cosine search over event embeddings (through the `semantic_recall` job in relay-workers, which hold the team model key), and, only when the opt-in graph is enabled, graph search. Each hit carries `event_ids`, the event type and actor, its `thread_id`, and `related_ids` (item, decision, question ids, `supersedes`, parent events, source segments), so the asking agent can follow links instead of querying a graph (ADR-0005). Embeddings are written when events are indexed, swept by the `embed_backlog` cron, and rebuilt by `relay replay --rebuild-graph`.

A meeting's decision belongs to the team, not to whoever spoke the line: the extractor leaves `decided_by` empty and the event's `thread_id` names the meeting, which the `decisions` tool reports as `Team decision in meeting "<title>"`. `decided_by` is only for deciders a caller names when publishing a decision (ADR-0013). Speaker labels come from diarization, which runs only when `RELAY_HF_TOKEN` is set; without it every segment's speaker is `SPEAKER_UNKNOWN`, and an action item gets an owner only when one is named.

Topic names and `supersedes` links come from the extractor: it is given the known topics and the still-current recent decisions (`ExtractionContext`), reuses a topic when it is the same thing, and names the decision a new one replaces.
