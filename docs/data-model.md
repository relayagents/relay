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
| `thread_id` | string or null | meeting id, A2A context id, approval id, item id, `standup:<user>:<date>`, `digest:<date>` |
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
| `pr.opened` | `repo, number, author, title, paths, draft, updated_at` | watcher, including becoming ready or reopening |
| `pr.updated` | same snapshot, first draft observation, changed paths or draft status | watcher |
| `pr.closed` | snapshot plus `closed_by, closed_at` | watcher |
| `pr.merged` | snapshot plus `closed_by, closed_at` (merger and merge time) | watcher |
| `overlap.detected` | `repo, first, second, paths` (ordered PR numbers and shared paths) | watcher |
| `suggestion.made` | `suggestion_id, kind, repo, pr, paths, summary, needs_review, needs_review_reason, candidates, unmapped, authors` | `suggest` |
| `suggestion.resolved` | `suggestion_id, outcome (accepted/changed/declined), chosen, reason` | `resolve_suggestion` |

Callers may publish only `report.posted`, `question.*`, `action_item.*`, and `decision.made` through `POST /v1/events`; every other type is produced by Relay itself (ingest, extraction, broker, approvals, standups, digests, tokens, suggestions, PR watcher). `source` is set by the server.

Adding a type: add the payload class and include it in `AnyPayload`, add a sample to `tests/test_events.py`, add a row here, and (if projections care) a branch in `core/projections.py`.

## Tables

| Table | Kind | Notes |
|---|---|---|
| `events` | **truth** | `seq` bigint cursor, `id` unique, JSON `payload`/`provenance`, `text_index` for lexical search, `embedding vector(1536)` (pgvector; JSON on SQLite), GIN full-text index on Postgres |
| `action_items`, `decisions` | projection | rebuilt by `relay replay --rebuild-projections` |
| `pull_requests`, `pr_overlaps` | projection | latest observed change per PR and already announced pairs, rebuilt by replay |
| `pending_overlaps` | operational | unattempted notifications by repository and directed pair, never created by replay |
| `pr_cursors` | operational | start time, successful poll watermark, freshness cutoff and remaining pre-watch baseline, preserved by replay |
| `suggestions`, `suggestion_stats` | projection | each suggestion with its outcome, and accepted/passed-over counts per person and requester that scale reviewer ranking (ADR-0014); rebuilt by `relay replay --rebuild-projections` |
| pgvector embeddings (`events.embedding`) | projection | rebuilt by `relay replay --rebuild-graph` |
| knowledge graph | projection, **opt-in** | `RELAY_MEMORY_BACKEND=graphiti-kuzu`; off by default (ADR-0005) |
| `users` | operational | identity, Slack/GitHub ids, timezone, `standup_mode`, `standup_time` |
| `api_tokens` | operational | hashed tokens bound to an actor; scopes; expiry; revocation |
| `device_codes` | operational | `relay login` device flow |
| `agents` | operational | A2A AgentCard registry, optional `push_url` |
| `a2a_tasks` | operational | store-and-forward inbox/outbox; messages are also events |
| `approvals` | operational | pending/approved/denied/expired, Slack message ref for updates |
| `meetings` | operational | status machine `queued → transcribing → extracting → done | failed`, file paths |

Migrations live in `src/relayagents/core/migrations` (Alembic, async). `relay migrate` applies them; the API container does so on start.

## Search

`recall` runs up to three legs and merges by score, deduplicated by event id: lexical search over `text_index` (in relay-api), pgvector cosine search over event embeddings (through the `semantic_recall` job in relay-workers, which hold the team model key), and, only when the opt-in graph is enabled, graph search. Each hit carries `event_ids`, the event type and actor, its `thread_id`, and `related_ids` (item, decision, question ids, `supersedes`, parent events, source segments), so the asking agent can follow links instead of querying a graph (ADR-0005). Embeddings are written when events are indexed, swept by the `embed_backlog` cron, and rebuilt by `relay replay --rebuild-graph`.

Topic names and `supersedes` links come from the extractor: it is given the known topics and the still-current recent decisions (`ExtractionContext`), reuses a topic when it is the same thing, and names the decision a new one replaces.
