"""The single definition of Relay's tool surface."""

from __future__ import annotations

import hashlib
from typing import Any

from relayagents.tools import handlers, schemas
from relayagents.tools.spec import ToolSpec


def _render_items(out: schemas.ItemsOutput) -> str:
    items = out.items
    if not items:
        return "no items"
    return "\n".join(
        f"{i.id}  [{i.status:<11}] {i.title}" + (f"  → {i.assignee}" if i.assignee else "")
        for i in items
    )


def _render_events(out: schemas.EventsOutput) -> str:
    evs = out.events
    if not evs:
        return "no events"
    lines = []
    for e in evs:
        p = e.payload.model_dump()
        text = next(
            (str(p[k]) for k in ("statement", "text", "title", "action", "answer") if p.get(k)), ""
        )
        lines.append(f"{e.ts:%Y-%m-%d %H:%M}  {e.id}  {e.type:<22} {e.actor.id:<18} {text[:80]}")
    return "\n".join(lines)


def _render_recall(out: schemas.RecallOutput) -> str:
    hits = out.hits
    if not hits:
        return "nothing found"
    return "\n".join(
        f"{h.score:.2f} {h.kind:<6} {h.text[:100]}  ({', '.join(h.event_ids) or h.ref or ''})"
        for h in hits
    )


def _render_decisions(out: schemas.DecisionsOutput) -> str:
    ds = out.decisions
    if not ds:
        return "no decisions"
    return "\n".join(  # one line per decision, whatever the stored text holds
        f"{d.decided_at:%Y-%m-%d}  {d.id}  {' '.join(d.statement.split())}  "
        f"({' '.join(d.attribution.split())})"
        + (f"  [superseded by {d.superseded_by}]" if d.superseded_by else "")
        for d in ds
    )


def _render_suggestion(out: schemas.SuggestOutput) -> str:
    needs = out.needs_review  # None for a contact
    lines = []
    if needs:
        lines.append(f"{'review needed' if needs.value else 'no review needed'}: {needs.reason}")
    for c in out.candidates:
        login = f"GitHub: {c.github_login}" if c.github_login else "GitHub login unknown"
        lines.append(f"{c.score:.3f}  {c.user} ({login})  {'; '.join(c.reasons)}")
    if not out.candidates and (needs is None or needs.value):
        lines.append("nobody to suggest")
    if out.unmapped:
        names = ", ".join(" ".join(name.split()) for name in out.unmapped)
        lines.append(f"not matched to one teammate: {names}")
    if out.candidates:
        request = f"request the review through {out.request_via} " if out.request_via else ""
        lines.append(f"{request}({out.event_id})")
    return "\n".join(lines)


def _audit_suggest(args: dict[str, Any]) -> dict[str, Any]:
    """Keep the audit record small: the size and hash of each file, and how many authors.

    A CODEOWNERS file can be 200000 characters and the log is append-only. The hash still shows
    whether two calls saw the same file. The authors that explain a ranking are kept on
    ``suggestion.made``; when the policy is off nothing was ranked, so none are kept at all.
    """
    out = dict(args)
    for key in ("codeowners", "policy"):
        text = out.get(key)
        if isinstance(text, str):
            out[key] = {"chars": len(text), "sha256": hashlib.sha256(text.encode()).hexdigest()}
    out["authors"] = {"count": len(out.get("authors") or {})}
    return out


TOOLS: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="recall",
        description="Hybrid search over team memory (graph + vectors + event log). Returns hits with provenance (event ids) so you can cite them.",
        input_model=schemas.RecallInput,
        output_model=schemas.RecallOutput,
        handler=handlers.recall,
        read_only=True,
        positional=("query",),
        render=_render_recall,
    ),
    ToolSpec(
        name="my_items",
        description="Your open action items, with the source meeting and current status.",
        input_model=schemas.MyItemsInput,
        output_model=schemas.ItemsOutput,
        handler=handlers.my_items,
        read_only=True,
        render=_render_items,
    ),
    ToolSpec(
        name="items",
        description="Action items for a teammate (--assignee) or the whole team.",
        input_model=schemas.ItemsInput,
        output_model=schemas.ItemsOutput,
        handler=handlers.items,
        read_only=True,
        render=_render_items,
    ),
    ToolSpec(
        name="events",
        description="Query the event log: by time window (--since 24h), type, thread, or actor ('me').",
        input_model=schemas.EventsInput,
        output_model=schemas.EventsOutput,
        handler=handlers.events,
        read_only=True,
        render=_render_events,
    ),
    ToolSpec(
        name="report",
        description="Publish what you did as a report.posted event. Source of truth for standups and item closure. Optionally close the item.",
        input_model=schemas.ReportInput,
        output_model=schemas.ReportOutput,
        handler=handlers.report,
        read_only=False,
        action_type="relay.report",
        positional=("text",),
        render=lambda o: (
            f"reported {o.event_id}" + (f", closed {o.closed_item_id}" if o.closed_item_id else "")
        ),
    ),
    ToolSpec(
        name="ask",
        description="Ask a teammate a question. They are told in Slack; if they have a registered agent it also receives the question over A2A. Threaded.",
        input_model=schemas.AskInput,
        output_model=schemas.AskOutput,
        handler=handlers.ask,
        read_only=False,
        action_type="relay.ask",
        positional=("user", "question"),
        render=lambda o: (
            (
                f"task {o.task_id} → {o.to_agent}"
                if o.task_id
                else "told the person in Slack (no agent registered)"
                if o.notified
                else "not delivered: no agent registered and the Slack DM failed (question recorded)"
            )
            + f" [{o.state}] thread {o.thread_id}"
            + (f"\n{o.answer}" if o.answer else "")
        ),
    ),
    ToolSpec(
        name="request_approval",
        description="Open an approval for an external action. The human resolves it in Slack; blocks until then (or timeout).",
        input_model=schemas.RequestApprovalInput,
        output_model=schemas.RequestApprovalOutput,
        handler=handlers.request_approval,
        read_only=False,
        action_type="generic",
        positional=("action",),
        render=lambda o: (
            f"{o.approval_id}: {o.status}"
            + (f" (edited: {o.edited_action})" if o.edited_action else "")
        ),
    ),
    ToolSpec(
        name="decisions",
        description="Decisions with dates, the meeting each came from, and superseded-by links, "
        "optionally filtered by topic.",
        input_model=schemas.DecisionsInput,
        output_model=schemas.DecisionsOutput,
        handler=handlers.decisions,
        read_only=True,
        render=_render_decisions,
    ),
    ToolSpec(
        name="post",
        description="Post to Slack through Relay's app with 'posted by X's agent' attribution.",
        input_model=schemas.PostInput,
        output_model=schemas.PostOutput,
        handler=handlers.post,
        read_only=False,
        action_type="slack.post.as_agent",
        positional=("text",),
        render=lambda o: f"posted {o.channel}/{o.ts} ({o.event_id})",
    ),
    ToolSpec(
        name="suggest",
        description="Ask who to involve. kind=review ranks possible reviewers for a pull request; kind=contact ranks who on the team knows about a topic or some files. Each comes with reasons. Nothing is sent to anyone.",
        input_model=schemas.SuggestInput,
        output_model=schemas.SuggestOutput,
        handler=handlers.suggest,
        read_only=False,
        action_type="relay.suggest",
        positional=("repo",),
        render=_render_suggestion,
        audit_arguments=_audit_suggest,
    ),
)

_BY_NAME = {t.name: t for t in TOOLS}


def get_tool(name: str) -> ToolSpec:
    try:
        return _BY_NAME[name]
    except KeyError as exc:
        raise KeyError(f"unknown tool {name!r}; known: {', '.join(_BY_NAME)}") from exc
