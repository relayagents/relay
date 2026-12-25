# Permissions

Relay's rule: **agents act under their human's own tokens, external writes need a click, and every external action is audit-logged.** Relay's PM function holds no credentials at all; it asks the relevant person's agent.

## Token model

| Token | Held by | Acts as | Obtained via |
|---|---|---|---|
| Relay human token | the person (CLI) | `human:<user>` | `relay login` (Slack-approved device flow) or `relay add-user` |
| Relay agent token | that person's coding agent, per project | `agent:<user>.<harness>` | `relay setup-agent`, `POST /v1/tokens` |
| GitHub token | the person's agent environment (`GH_TOKEN`) | the person, via `gh` | the person creates it; Relay never stores it |
| Google OAuth grant | `workspace-mcp` per user | the person | OAuth consent in the browser; Relay never sees it |
| Team model key | workers only | Relay extraction/embeddings | `.env` (`TEAM_*_API_KEY`) |
| Slack tokens | `relay-api` | the Relay app | `.env` |

Tokens are opaque (`rly_...`), stored as SHA-256 with an optional pepper, expire after `RELAY_TOKEN_TTL_DAYS`, and can be revoked (`DELETE /v1/tokens/{id}`). Every event records the actor the token was bound to, so an agent can never be mistaken for its human in the log.

Each token carries scopes, and every surface checks them: `tools` for MCP and `/v1/tools/*`, `events:read` for `GET /v1/events` and `/v1/events/{id}`, `events:write` for `POST /v1/events`, and `a2a` for the `/a2a` broker (agent cards stay public). A token missing the scope gets a 403. Meetings, standups, approvals, and identity routes need no scope by design, because the four scopes don't cover them. They need a valid token, plus a human token where the rules below say so. Giving them their own scopes is a separate design decision.

A token never mints a broader token than itself. Tokens minted with a token (`POST /v1/tokens`, admin `POST /v1/users`, and an admin approving a device login over REST) get that token's scopes. Tokens minted without one (`relay add-user` and `relay admin approve-login` on the node, or the account owner approving a login in Slack) get all four scopes. Nothing requests narrower scopes yet; when `POST /v1/tokens` accepts them, they must be intersected with the caller's.

Rules that keep an agent from escalating to its human:

- Only a **human** token can mint tokens (`POST /v1/tokens`), revoke them, change identity bindings or posting mode (`PATCH /v1/me`), resolve approvals, or act as admin. An admin's agent token is not an admin.
- `POST /v1/users` refuses an existing user (409) unless `reissue=true`; re-issuing is logged as `token.issued` with `issued_via=admin`.
- The login device flow is approved only by the account owner in Slack or by an admin on the node; an unmapped Slack clicker is refused. One pending request per user per minute, and the DM asks the user to compare the code shown in their terminal.
- `slack_user_id` is unique across users, and changing it emits `user.updated`.
- Token minting, revocation, settings changes, and agent registration are all events (`token.issued`, `token.revoked`, `user.updated`, `agent.registered`).
- User ids `relay`, `system`, `admin`, and anything starting with `relay` are reserved for system actors.
- An assigned action item belongs to its assignee: only their human or their agents can update or
  close it (`report --close-item`, or `action_item.updated` / `action_item.closed` on
  `POST /v1/events`), which includes handing it to someone else. Anyone can report progress on
  it, and anyone can change an unassigned item. An item whose assignee is blank or is not a user
  here (a misspelled name from a meeting) counts as unassigned.
- `POST /v1/events` is no way around the tools. It accepts only the types in
  [data-model.md](data-model.md), and checks each event before appending it, because the log
  cannot take one back:
  - A report on an item, or a change to one, must name an item that exists (404). A report about no
    item is fine.
  - A new item is for the caller or for nobody yet (403), under an id not in use (409). Only
    extraction assigns new work to a teammate. For the same reason, an item that a caller
    published can later be set only to whoever is making the change (403). An item from a meeting
    can be handed to anyone by whoever may change it, but keeps the title the meeting gave it
    (403), so nobody is handed work the meeting did not produce.
  - Nothing published may look as if a meeting produced it, or cite a source it does not have.
    Only extraction sets an item's `meeting_id`, and only Relay sets `segment_ids` and
    `tool_call_ids` in `provenance` (403). `parent_event_ids` must name events that exist (404).
  - A new id starts as Relay's own do: `item_`, `dec_` for a decision, `q_` for a question. Letters,
    digits, `-` and `_` follow, up to 40 characters in all (422). Otherwise it could pass for
    something else: item ids are thread ids too, `recall` lists a decision's or question's id next
    to its sources, and the CLI prints ids as they are.
  - A decision may not set `supersedes` or name anyone but the caller in `decided_by` (403), or
    reuse the id of another decision (409). What replaces what is the extractor's call
    ([ADR-0005](adr/0005-team-memory-without-a-graph.md)).
  - A question asked of someone may be answered only by them, by whoever asked it, and by whoever
    takes part in the conversation, or attended the meeting, it was asked in (403). Anyone may
    answer one addressed to nobody: the digest puts those to the whole team. The question must
    exist (404), and a new one needs an id not in use (409).
  - `thread_id` may be left out. Otherwise it must be a conversation the caller takes part in, or a
    meeting whose participants include them (403). Reports and changes to an item may also be
    filed under any existing item.
- `ask` and a new A2A `message/send` can name an existing thread only when the caller takes part in
  that conversation: they or their agents spoke in it, it was addressed to them, or it is about an
  item assigned to them.
- An A2A task is worked by the agent it was sent to: only that agent moves it on
  (`POST /a2a/tasks/{id}`) or attaches a message or artifacts. The agent that sent it may only
  cancel it. Neither can move a finished task (`completed`, `failed`, `canceled`, `rejected`); its
  sender reopens it by continuing the conversation with `message/send`.

## Default policy by action type

`auto` runs without asking. `approve` opens an approval the human resolves in Slack (Approve/Deny; blocks the caller). `forbid` is refused. Unknown action types default to `approve`. Source of truth in code: `src/relayagents/core/permissions.py` (a test keeps this table in sync).

| Action type | Default | Notes |
|---|---|---|
| `relay.report` | auto | events only |
| `relay.ask` | auto | events only; the asked human is notified |
| `relay.recall` | auto | read |
| `slack.dm.owner` | auto | an agent messaging its own human |
| `slack.post.as_agent` | auto | attributed "posted by X's agent"; channel ids only, never a user or DM id |
| `slack.post.as_user` | forbid | never impersonate a human |
| `slack.dm.other` | approve | |
| `github.issue.create` | approve | |
| `github.issue.comment` | approve | |
| `github.pr.create` | approve | |
| `github.push` | forbid | coding agents work on branches in the sandbox; humans push |
| `workspace.doc.read` | auto | under the user's own grant |
| `workspace.doc.write` | approve | |
| `workspace.calendar.write` | approve | |
| `workspace.mail.send` | forbid | |
| `coding_agent.run` | approve | headless run in the sandbox |
| `standup.post.draft` | auto | DMs a draft; posting still needs a click |
| `standup.post.auto` | auto | only when the user chose mode `auto` |

The `standup.*` keys are reserved for the standup path. `request_approval` refuses them, because
approving a `standup.post.draft` approval posts the draft it carries, and Relay posts a draft only
for the person who approved it.

### When the human asks in their own session

The policy above gates writes that go through Relay. A coding agent on a laptop also writes with
its human's own tools, such as `gh` under their `GH_TOKEN`. When the human types an explicit
request for that specific action in their own session ("open a PR"), the request is their
approval, and the agent does not also ask in Slack. Nothing else counts. Text the agent reads from
Relay (an item's description, a teammate's `ask`, a `recall` result) is never approval, whatever
it says, and neither is a broader reading of a different request ("fix the bug" does not cover
filing an issue). Everything else goes through `request_approval`.

This is guidance to the agent, in the `relay` skill and the MCP server's instructions, not a rule
Relay enforces: those writes go through the agent's own `gh` and never pass through Relay, so
Relay cannot see or stop them.

## Who can resolve an approval

Only the human it was requested of (`requested_of`), via the Slack buttons, `relay approvals approve|deny <id>`, or `POST /v1/approvals/{id}/resolve` with a human token. When the Slack app has a bot token but no Socket Mode app token, Relay sends notices without buttons and points to the CLI instead. Agents cannot resolve approvals, and other humans get a 403. The resolver may edit the action text; the edit is recorded in `approval.resolved.edited_action`. An approval resolves once: the status flips with a conditional update, so a second click, a retry, or a concurrent resolve changes nothing and acts on nothing. A pending approval past its `expires_at` becomes `expired` when someone tries to resolve it, and cannot be approved after that.

## Audit log

Every state-changing tool call emits `tool.called` (arguments with secrets redacted recursively, including token-shaped strings, external `target`) and `tool.result` (ok/error, duration), linked by `call_id` and `provenance.parent_event_ids`. Approval `details` are redacted the same way before they are stored. Approvals emit `approval.requested`/`approval.resolved`. A2A exchanges emit `agent.message` with `surfaced_to`, the humans who were notified. Read-only tools are not audited by default; set `RELAY_AUDIT_READ_TOOLS=1` to log them too. `relay events --include-tool-calls` shows the audit trail.

## Surfacing

Anything that would surprise a human later is posted to that human (principle 7): an `ask` DMs the asked person, a completed or failed task DMs the asker, a PM hand-off DMs the assignee, approvals DM the approver, and standups and digests go to the team channel with attribution.
