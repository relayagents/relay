"""Reviewer suggestions (ADR-0014): projections, scoring, and the two tools."""

from __future__ import annotations

import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from relayagents.core import projections
from relayagents.core.config import Settings
from relayagents.core.events import (
    Actor,
    Event,
    SuggestionCandidate,
    SuggestionMade,
    SuggestionResolved,
)
from relayagents.core.models import SuggestionRow, UserRow
from relayagents.core.store import EventStore
from relayagents.core.suggestions import resolve_identities, score_reviewers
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


# ---- scoring --------------------------------------------------------------------------------

WEIGHTS = {"w_ownership": 1.0, "w_familiarity": 1.0, "prior": 5.0}


def test_scoring_settings_defaults_and_bounds(settings: Settings) -> None:
    assert (
        settings.suggest_weight_ownership,
        settings.suggest_weight_familiarity,
        settings.suggest_outcome_prior,
    ) == (1.0, 1.0, 5.0)
    # A prior of zero would divide by zero for someone with no history.
    with pytest.raises(ValidationError):
        Settings(suggest_outcome_prior=0, _env_file=None)  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        Settings(suggest_weight_ownership=-1, _env_file=None)  # type: ignore[call-arg]


def test_score_reviewers_ranks_and_explains() -> None:
    paths = ["src/api/auth.py", "src/api/users.py", "docs/x.md", "README.md"]
    out = score_reviewers(
        paths=paths,
        owners_by_path={
            p: (["ada", "grace"] if p.startswith("src/api/") else ["ada"]) for p in paths
        },
        commits_by_user={"grace": 12, "linus": 6, "ada": 2},
        total_commits=20,
        stats={"linus": (1, 17)},
        requester="ada",
        **WEIGHTS,
    )
    assert [(s.user, s.score) for s in out] == [("grace", 1.1), ("linus", 0.078)]
    assert out[0].reasons == (
        "code owner of 2 of 4 changed files",
        "wrote 12 of the last 20 commits to these files",
    )
    assert out[1].reasons == (
        "wrote 6 of the last 20 commits to these files",
        "earlier suggestions accepted 1 of 18 times",
    )


def test_score_reviewers_requester_only_gives_no_candidates() -> None:
    assert (
        score_reviewers(
            paths=["a.py"],
            owners_by_path={"a.py": ["ada"]},
            commits_by_user={"ada": 3},
            total_commits=3,
            stats={},
            requester="ada",
            **WEIGHTS,
        )
        == []
    )


def test_score_reviewers_breaks_ties_by_user_id() -> None:
    out = score_reviewers(
        paths=["a.py"],
        owners_by_path={"a.py": ["linus", "grace"]},
        commits_by_user={},
        total_commits=0,
        stats={},
        requester="ada",
        **WEIGHTS,
    )
    assert [(s.user, s.score) for s in out] == [("grace", 1.0), ("linus", 1.0)]


def test_score_reviewers_weights_change_the_order() -> None:
    args = {
        "paths": ["a.py"],
        "owners_by_path": {"a.py": ["grace"]},
        "commits_by_user": {"linus": 9},
        "total_commits": 10,
        "stats": {},
        "requester": "ada",
        "prior": 5.0,
    }
    owner_first = score_reviewers(w_ownership=1.0, w_familiarity=1.0, **args)
    author_first = score_reviewers(w_ownership=0.5, w_familiarity=1.0, **args)
    assert [s.user for s in owner_first] == ["grace", "linus"]
    assert [s.user for s in author_first] == ["linus", "grace"]


def test_score_reviewers_without_paths_or_commits_is_empty() -> None:
    assert (
        score_reviewers(
            paths=[],
            owners_by_path={},
            commits_by_user={"grace": 0},
            total_commits=0,
            stats={},
            requester="ada",
            **WEIGHTS,
        )
        == []
    )


async def test_resolve_identities(services: Services, team: dict[str, dict[str, str]]) -> None:
    async with services.db.session() as session:
        grace = await session.get(UserRow, "grace")
        linus = await session.get(UserRow, "linus")
        assert grace is not None and linus is not None
        grace.github_login, grace.email = "Grace-GH", "grace@example.com"
        linus.github_login = "linus-gh"
        await session.commit()

        mapped, unmapped = await resolve_identities(
            session,
            [
                "@grace-gh",
                "GRACE@example.com",
                "1234+grace-gh@users.noreply.github.com",
                "linus-gh",
                "linus-gh@users.noreply.github.com",
                "@relayagents/core",
                "stranger@example.com",
                "@nobody-gh",
            ],
        )
    assert mapped == {
        "@grace-gh": "grace",
        "GRACE@example.com": "grace",
        "1234+grace-gh@users.noreply.github.com": "grace",
        "linus-gh": "linus",
        "linus-gh@users.noreply.github.com": "linus",
    }
    assert unmapped == ["@nobody-gh", "@relayagents/core", "stranger@example.com"]


async def test_resolve_identities_leaves_shared_bindings_unmapped(
    services: Services, team: dict[str, dict[str, str]]
) -> None:
    # Each person types in their own GitHub login and email, and nothing verifies them, so two
    # people can hold the same one. Relay does not pick between them.
    async with services.db.session() as session:
        ada = await session.get(UserRow, "ada")
        grace = await session.get(UserRow, "grace")
        linus = await session.get(UserRow, "linus")
        assert ada is not None and grace is not None and linus is not None
        ada.github_login = "ada-gh"
        grace.github_login, grace.email = "shared-gh", "pair@example.com"
        linus.github_login, linus.email = "Shared-GH", "Pair@Example.com"
        await session.commit()

        mapped, unmapped = await resolve_identities(
            session,
            [
                "@shared-gh",
                "pair@example.com",
                "shared-gh@users.noreply.github.com",
                "@ada-gh",
            ],
        )
    assert mapped == {"@ada-gh": "ada"}
    assert unmapped == [
        "@shared-gh",
        "pair@example.com",
        "shared-gh@users.noreply.github.com",
    ]


async def test_resolve_identities_with_nobody_bound(
    services: Services, team: dict[str, dict[str, str]]
) -> None:
    async with services.db.session() as session:
        assert await resolve_identities(session, ["@grace-gh", ""]) == ({}, ["@grace-gh"])
