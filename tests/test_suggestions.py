"""Reviewer suggestions (ADR-0014): projections, scoring, and the two tools."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from relayagents.core import projections
from relayagents.core.events import (
    Actor,
    Event,
    SuggestionCandidate,
    SuggestionMade,
    SuggestionResolved,
)
from relayagents.core.models import SuggestionRow
from relayagents.core.store import EventStore
from relayagents.tools.context import Services

# ---- projections ----------------------------------------------------------------------------


async def _made(session: AsyncSession, sid: str, *candidates: str, requester: str = "ada") -> None:
    ev = Event.new(
        SuggestionMade(
            suggestion_id=sid,
            repo="relayagents/relay",
            paths=["src/api/auth.py"],
            needs_review=True,
            needs_review_reason="changed files outside the ignore list",
            candidates=[
                SuggestionCandidate(user=u, score=1.0 - i / 10) for i, u in enumerate(candidates)
            ],
        ),
        actor=Actor.agent(f"{requester}.claude-code"),
        source="api",
        thread_id=sid,
    )
    await EventStore(session).append(ev)
    await projections.apply(session, ev)


async def _resolved(
    session: AsyncSession,
    sid: str,
    outcome: str,
    *,
    chosen: str | None = None,
    reason: str | None = None,
) -> None:
    ev = Event.new(
        SuggestionResolved(suggestion_id=sid, outcome=outcome, chosen=chosen, reason=reason),  # type: ignore[arg-type]
        actor=Actor.agent("ada.claude-code"),
        source="api",
        thread_id=sid,
    )
    await EventStore(session).append(ev)
    await projections.apply(session, ev)


async def test_resolution_updates_counts(services: Services) -> None:
    async with services.db.session() as session:
        await _made(session, "sug_1", "grace", "linus")
        await _resolved(session, "sug_1", "changed", chosen="linus")
        await _made(session, "sug_2", "grace")
        await _resolved(session, "sug_2", "declined", reason="wrong_person")
        await _made(session, "sug_3", "grace")
        await _resolved(session, "sug_3", "declined", reason="no_review_needed")
        await _made(session, "sug_4", "grace")
        await _resolved(session, "sug_4", "accepted", chosen="grace")
        await session.commit()

        assert await projections.suggestion_stats(session, "review") == {
            "grace": (1, 2),
            "linus": (1, 0),
        }
        row = await session.get(SuggestionRow, "sug_1")
        assert row is not None
        assert (row.requester, row.top_candidate, row.status, row.chosen) == (
            "ada",
            "grace",
            "changed",
            "linus",
        )
        assert row.resolved_at is not None


async def test_duplicate_resolution_counts_once_and_rebuild_matches(services: Services) -> None:
    async with services.db.session() as session:
        await _made(session, "sug_1", "grace")
        await _resolved(session, "sug_1", "accepted", chosen="grace")
        # A second resolution is already in the log (the tool refuses it; replay must too).
        await _resolved(session, "sug_1", "declined", reason="wrong_person")
        await session.commit()

        live = await projections.suggestion_stats(session, "review")
        assert live == {"grace": (1, 0)}

        await projections.rebuild(session, EventStore(session))
        await session.commit()
        assert await projections.suggestion_stats(session, "review") == live
        row = await session.get(SuggestionRow, "sug_1")
        assert row is not None and row.status == "accepted"


async def test_resolution_for_unknown_suggestion_is_ignored(services: Services) -> None:
    async with services.db.session() as session:
        await _resolved(session, "sug_missing", "accepted", chosen="grace")
        await session.commit()
        assert await projections.suggestion_stats(session, "review") == {}


async def test_suggestion_without_candidates_has_no_top_candidate(services: Services) -> None:
    async with services.db.session() as session:
        await _made(session, "sug_1")
        await _resolved(session, "sug_1", "declined", reason="wrong_person")
        await session.commit()
        row = await session.get(SuggestionRow, "sug_1")
        assert row is not None and row.top_candidate is None and row.status == "declined"
        assert await projections.suggestion_stats(session, "review") == {}
