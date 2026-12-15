"""Reviewer suggestions (ADR-0014): projections, scoring, and the two tools."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from typing import Any

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from relayagents.core import projections
from relayagents.core.codeowners import parse_codeowners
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
from relayagents.core.suggestions import match_paths, resolve_identities, score_reviewers
from relayagents.tools import handlers
from relayagents.tools.context import Services
from relayagents.tools.rest import TOOLS_PREFIX
from tests.conftest import auth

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
    requester: str = "ada",
) -> None:
    ev = Event.new(
        SuggestionResolved(suggestion_id=sid, outcome=outcome, chosen=chosen, reason=reason),  # type: ignore[arg-type]
        actor=Actor.agent(f"{requester}.claude-code"),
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


async def test_one_requester_counts_only_so_far_against_one_person(services: Services) -> None:
    # Counts are shared by the team, so one teammate must not be able to bury another by
    # declining them over and over. Each requester's outcomes count up to a cap per person.
    async with services.db.session() as session:
        for i in range(8):
            await _made(session, f"sug_a{i}", "grace")
            await _resolved(session, f"sug_a{i}", "declined", reason="wrong_person")
        for i in range(2):
            await _made(session, f"sug_l{i}", "grace", requester="linus")
            await _resolved(
                session, f"sug_l{i}", "declined", reason="wrong_person", requester="linus"
            )
        for i in range(7):
            await _made(session, f"sug_ok{i}", "grace")
            await _resolved(session, f"sug_ok{i}", "accepted", chosen="grace")
        await session.commit()

        assert await projections.suggestion_stats(session, "review") == {"grace": (7, 10)}
        assert await projections.suggestion_stats(session, "review", cap=5) == {"grace": (5, 7)}
        assert await projections.suggestion_stats(session, "review", cap=1) == {"grace": (1, 2)}

        await projections.rebuild(session, EventStore(session))
        await session.commit()
        assert await projections.suggestion_stats(session, "review", cap=5) == {"grace": (5, 7)}


# ---- scoring --------------------------------------------------------------------------------

WEIGHTS = {"w_ownership": 1.0, "w_familiarity": 1.0, "prior": 5.0}


def test_scoring_settings_defaults_and_bounds(settings: Settings) -> None:
    assert (
        settings.suggest_weight_ownership,
        settings.suggest_weight_familiarity,
        settings.suggest_outcome_prior,
    ) == (1.0, 1.0, 5.0)
    assert settings.suggest_outcome_cap == 5
    with pytest.raises(ValidationError):
        Settings(suggest_outcome_cap=0, _env_file=None)  # type: ignore[call-arg]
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


# ---- the tools ------------------------------------------------------------------------------

CODEOWNERS = "*  @ada-gh\n/src/api/  @grace-gh @relayagents/core\n"
SUGGEST = f"{TOOLS_PREFIX}/suggest"
RESOLVE = f"{TOOLS_PREFIX}/resolve_suggestion"
Team = dict[str, dict[str, str]]


async def _bind(
    services: Services, user_id: str, *, github_login: str | None = None, email: str | None = None
) -> None:
    async with services.db.session() as session:
        user = await session.get(UserRow, user_id)
        assert user is not None
        if github_login:
            user.github_login = github_login
        if email:
            user.email = email
        await session.commit()


@pytest.fixture
async def bound(services: Services, team: Team) -> Team:
    """grace is known by her GitHub login, linus only by his commit email."""
    await _bind(services, "grace", github_login="grace-gh")
    await _bind(services, "linus", email="linus@example.com")
    return team


def _body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "repo": "relayagents/relay",
        "pr": 7,
        "paths": ["src/api/auth.py"],
        "codeowners": CODEOWNERS,
    }
    body.update(overrides)
    return body


async def _events(client: httpx.AsyncClient, token: str, etype: str) -> list[dict[str, Any]]:
    r = await client.get("/v1/events", params={"type": [etype]}, headers=auth(token))
    assert r.status_code == 200, r.text
    return list(r.json())


async def _suggest_ok(client: httpx.AsyncClient, token: str, **overrides: Any) -> dict[str, Any]:
    r = await client.post(SUGGEST, json=_body(**overrides), headers=auth(token))
    assert r.status_code == 200, r.text
    return dict(r.json())


async def test_suggest_ranks_and_records(client: httpx.AsyncClient, bound: Team) -> None:
    out = await _suggest_ok(
        client,
        bound["ada"]["agent"],
        paths=["src/api/auth.py", "uv.lock"],
        policy='[review]\nignore = ["*.lock"]\n',
        authors={"linus@example.com": 3, "stranger@example.com": 1},
        summary="Tighten token checks",
    )
    assert out["needs_review"] == {"value": True, "reason": "changed files outside the ignore list"}
    assert [(c["user"], c["github_login"], c["score"]) for c in out["candidates"]] == [
        ("grace", "grace-gh", 1.0),
        ("linus", None, 0.75),
    ]
    assert out["candidates"][0]["reasons"] == ["code owner of 1 of 1 changed files"]
    assert out["candidates"][1]["reasons"] == ["wrote 3 of the last 4 commits to these files"]
    # "@ada-gh" owns no file that was scored here, so it is not reported.
    assert out["unmapped"] == ["@relayagents/core", "stranger@example.com"]
    assert out["request_via"] == "github"

    (made,) = await _events(client, bound["ada"]["human"], "suggestion.made")
    assert made["thread_id"] == made["payload"]["suggestion_id"] == out["suggestion_id"]
    assert made["actor"] == {"kind": "agent", "id": bound["ada"]["agent_id"]}
    assert made["payload"]["paths"] == ["src/api/auth.py", "uv.lock"]
    assert made["payload"]["summary"] == "Tighten token checks"
    assert [c["user"] for c in made["payload"]["candidates"]] == ["grace", "linus"]
    assert made["payload"]["unmapped"] == out["unmapped"]


async def test_suggest_policy_off_records_no_suggestion(
    client: httpx.AsyncClient, bound: Team
) -> None:
    out = await _suggest_ok(
        client, bound["ada"]["agent"], policy='[review]\nmode = "off"\nrequest_via = "chat"\n'
    )
    assert out == {
        "suggestion_id": None,
        "needs_review": {
            "value": False,
            "reason": "review suggestions are off for this repository",
        },
        "candidates": [],
        "unmapped": [],
        "request_via": "chat",
    }
    assert await _events(client, bound["ada"]["human"], "suggestion.made") == []


async def test_suggest_all_paths_ignored(client: httpx.AsyncClient, bound: Team) -> None:
    out = await _suggest_ok(
        client,
        bound["ada"]["agent"],
        paths=["uv.lock"],
        policy='[review]\nignore = ["*.lock"]\n',
    )
    assert out["needs_review"] == {
        "value": False,
        "reason": "every changed file is on the ignore list",
    }
    assert out["candidates"] == [] and out["suggestion_id"]


async def test_suggest_requester_is_only_owner_and_author(
    client: httpx.AsyncClient, bound: Team, services: Services
) -> None:
    await _bind(services, "ada", github_login="ada-gh", email="ada@example.com")
    out = await _suggest_ok(
        client,
        bound["ada"]["agent"],
        codeowners="* @ada-gh\n",
        authors={"ada@example.com": 4},
    )
    assert out["needs_review"]["value"] is True
    assert out["candidates"] == [] and out["unmapped"] == [] and out["suggestion_id"]


async def test_suggest_merges_one_person_under_several_identities(
    client: httpx.AsyncClient, bound: Team, services: Services
) -> None:
    await _bind(services, "linus", github_login="linus-gh")
    out = await _suggest_ok(
        client,
        bound["ada"]["agent"],
        codeowners=None,
        authors={"linus@example.com": 2, "99+linus-gh@users.noreply.github.com": 2},
    )
    assert [(c["user"], c["score"], c["reasons"]) for c in out["candidates"]] == [
        ("linus", 1.0, ["wrote 4 of the last 4 commits to these files"])
    ]


async def test_suggest_limit_keeps_the_best(client: httpx.AsyncClient, bound: Team) -> None:
    out = await _suggest_ok(
        client, bound["ada"]["agent"], authors={"linus@example.com": 1}, limit=1
    )
    assert [c["user"] for c in out["candidates"]] == ["grace"]
    (made,) = await _events(client, bound["ada"]["human"], "suggestion.made")
    assert [c["user"] for c in made["payload"]["candidates"]] == ["grace"]


async def test_suggest_bad_policy_is_a_clean_error(client: httpx.AsyncClient, bound: Team) -> None:
    r = await client.post(
        SUGGEST, json=_body(policy="not toml ["), headers=auth(bound["ada"]["agent"])
    )
    assert r.status_code == 400
    assert "invalid .relay/policy.toml" in r.json()["detail"]
    assert await _events(client, bound["ada"]["human"], "suggestion.made") == []


async def test_suggest_needs_at_least_one_path(client: httpx.AsyncClient, bound: Team) -> None:
    r = await client.post(SUGGEST, json=_body(paths=[]), headers=auth(bound["ada"]["agent"]))
    assert r.status_code == 422


async def test_resolve_then_ranking_changes(client: httpx.AsyncClient, bound: Team) -> None:
    agent = bound["ada"]["agent"]
    for _ in range(5):
        sid = (await _suggest_ok(client, agent))["suggestion_id"]
        r = await client.post(
            RESOLVE,
            json={"suggestion_id": sid, "outcome": "declined", "reason": "wrong_person"},
            headers=auth(agent),
        )
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "declined"
    out = await _suggest_ok(client, agent)
    assert [(c["user"], c["score"], c["reasons"]) for c in out["candidates"]] == [
        (
            "grace",
            0.5,
            ["code owner of 1 of 1 changed files", "earlier suggestions accepted 0 of 5 times"],
        )
    ]


async def test_accept_defaults_to_the_top_candidate(client: httpx.AsyncClient, bound: Team) -> None:
    agent = bound["ada"]["agent"]
    sid = (await _suggest_ok(client, agent))["suggestion_id"]
    # The human's own token resolves it too: the suggestion belongs to the person, not the agent.
    r = await client.post(
        RESOLVE,
        json={"suggestion_id": sid, "outcome": "accepted"},
        headers=auth(bound["ada"]["human"]),
    )
    assert r.status_code == 200, r.text
    (resolved,) = await _events(client, bound["ada"]["human"], "suggestion.resolved")
    assert resolved["id"] == r.json()["event_id"]
    assert resolved["thread_id"] == sid
    assert resolved["payload"]["chosen"] == "grace"


@pytest.mark.parametrize(
    ("who", "body", "message"),
    [
        ("grace", {"outcome": "accepted"}, "only the person who asked"),
        ("ada", {"outcome": "changed"}, "outcome 'changed' needs chosen"),
        ("ada", {"outcome": "declined"}, "outcome 'declined' needs reason"),
        ("ada", {"outcome": "changed", "chosen": "nobody"}, "unknown user: nobody"),
        ("ada", {"outcome": "accepted", "chosen": "@Nobody"}, "unknown user: nobody"),
    ],
)
async def test_resolve_rejections(
    client: httpx.AsyncClient, bound: Team, who: str, body: dict[str, str], message: str
) -> None:
    sid = (await _suggest_ok(client, bound["ada"]["agent"]))["suggestion_id"]
    r = await client.post(
        RESOLVE, json={"suggestion_id": sid, **body}, headers=auth(bound[who]["agent"])
    )
    assert r.status_code == 400
    assert message in r.json()["detail"]
    assert await _events(client, bound["ada"]["human"], "suggestion.resolved") == []


async def test_resolve_unknown_suggestion(client: httpx.AsyncClient, bound: Team) -> None:
    r = await client.post(
        RESOLVE,
        json={"suggestion_id": "sug_missing", "outcome": "accepted"},
        headers=auth(bound["ada"]["agent"]),
    )
    assert r.status_code == 400
    assert "no such suggestion: sug_missing" in r.json()["detail"]


async def test_accept_with_no_candidates_is_refused(client: httpx.AsyncClient, bound: Team) -> None:
    out = await _suggest_ok(client, bound["ada"]["agent"], codeowners=None)
    assert out["candidates"] == []
    r = await client.post(
        RESOLVE,
        json={"suggestion_id": out["suggestion_id"], "outcome": "accepted"},
        headers=auth(bound["ada"]["agent"]),
    )
    assert r.status_code == 400
    assert "nothing to accept" in r.json()["detail"]


async def test_resolve_twice_is_rejected_and_counts_once(
    client: httpx.AsyncClient, bound: Team, services: Services
) -> None:
    agent = bound["ada"]["agent"]
    sid = (await _suggest_ok(client, agent))["suggestion_id"]
    body = {"suggestion_id": sid, "outcome": "accepted"}
    first = await client.post(RESOLVE, json=body, headers=auth(agent))
    second = await client.post(RESOLVE, json=body, headers=auth(agent))
    assert first.status_code == 200, first.text
    assert second.status_code == 400
    assert f"suggestion {sid} is already resolved" in second.json()["detail"]
    assert len(await _events(client, bound["ada"]["human"], "suggestion.resolved")) == 1
    async with services.db.session() as session:
        assert await projections.suggestion_stats(session, "review") == {"grace": (1, 0)}


async def test_picking_someone_else_counts_for_them_and_against_the_top(
    client: httpx.AsyncClient, bound: Team, services: Services
) -> None:
    agent = bound["ada"]["agent"]
    sid = (await _suggest_ok(client, agent))["suggestion_id"]
    r = await client.post(
        RESOLVE,
        json={"suggestion_id": sid, "outcome": "changed", "chosen": "@linus"},
        headers=auth(agent),
    )
    assert r.status_code == 200, r.text
    async with services.db.session() as session:
        assert await projections.suggestion_stats(session, "review") == {
            "grace": (0, 1),
            "linus": (1, 0),
        }


@pytest.mark.parametrize(
    "overrides",
    [
        {"paths": ["a" * 1025]},
        {"paths": [""]},
        {"authors": {"x" * 321 + "@example.com": 1}},
        {"authors": {"grace@example.com": -1}},
        {"authors": {f"u{i}@example.com": 1 for i in range(501)}},
        {"repo": "not a repo"},
    ],
)
async def test_suggest_refuses_oversized_or_malformed_input(
    client: httpx.AsyncClient, bound: Team, overrides: dict[str, Any]
) -> None:
    r = await client.post(SUGGEST, json=_body(**overrides), headers=auth(bound["ada"]["agent"]))
    assert r.status_code == 422, r.text


async def test_suggest_refuses_more_matching_than_the_budget(
    client: httpx.AsyncClient, bound: Team
) -> None:
    # 5000 rules x 250 files is 1250000 pattern matches; the budget is 1000000.
    r = await client.post(
        SUGGEST,
        json=_body(
            paths=[f"src/f{i}.py" for i in range(250)],
            codeowners="\n".join(f"/other{i}/ @grace-gh" for i in range(5000)),
        ),
        headers=auth(bound["ada"]["agent"]),
    )
    assert r.status_code == 400
    assert r.json()["detail"] == (
        "too much to match: 5000 CODEOWNERS rules and 0 ignore patterns x 250 changed files;"
        " send at most 200 paths"
    )
    assert await _events(client, bound["ada"]["human"], "suggestion.made") == []


async def test_suggest_counts_a_repeated_path_once(client: httpx.AsyncClient, bound: Team) -> None:
    out = await _suggest_ok(
        client, bound["ada"]["agent"], paths=["src/api/auth.py", "./src/api/auth.py", "README.md"]
    )
    assert out["candidates"][0]["reasons"] == ["code owner of 1 of 2 changed files"]


async def test_accepting_someone_other_than_the_top_is_recorded_as_changed(
    client: httpx.AsyncClient, bound: Team, services: Services
) -> None:
    agent = bound["ada"]["agent"]
    sid = (await _suggest_ok(client, agent))["suggestion_id"]
    r = await client.post(
        RESOLVE,
        json={"suggestion_id": sid, "outcome": "accepted", "chosen": "linus"},
        headers=auth(agent),
    )
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "changed"
    async with services.db.session() as session:
        assert await projections.suggestion_stats(session, "review") == {
            "grace": (0, 1),
            "linus": (1, 0),
        }


async def test_the_person_who_asked_cannot_be_the_reviewer(
    client: httpx.AsyncClient, bound: Team
) -> None:
    agent = bound["ada"]["agent"]
    sid = (await _suggest_ok(client, agent))["suggestion_id"]
    r = await client.post(
        RESOLVE,
        json={"suggestion_id": sid, "outcome": "changed", "chosen": "me"},
        headers=auth(agent),
    )
    assert r.status_code == 400
    assert "cannot review their own change" in r.json()["detail"]


async def test_suggest_splits_paths_pasted_as_one_block(
    client: httpx.AsyncClient, bound: Team
) -> None:
    # `git diff --name-only` output handed over whole is one string with a path per line.
    out = await _suggest_ok(client, bound["ada"]["agent"], paths=["src/api/auth.py\nREADME.md\n"])
    assert out["candidates"][0]["reasons"] == ["code owner of 1 of 2 changed files"]
    (made,) = await _events(client, bound["ada"]["human"], "suggestion.made")
    assert made["payload"]["paths"] == ["src/api/auth.py", "README.md"]


async def test_suggest_refuses_control_characters_in_a_path(
    client: httpx.AsyncClient, bound: Team
) -> None:
    r = await client.post(
        SUGGEST, json=_body(paths=["src/a\x00b.py"]), headers=auth(bound["ada"]["agent"])
    )
    assert r.status_code == 422, r.text


async def test_suggest_caps_paths_after_splitting(client: httpx.AsyncClient, bound: Team) -> None:
    block = "\n".join(f"src/f{i}.py" for i in range(501))
    r = await client.post(SUGGEST, json=_body(paths=[block]), headers=auth(bound["ada"]["agent"]))
    assert r.status_code == 422, r.text
    assert "at most 500 paths" in r.text


# ---- matching cost --------------------------------------------------------------------------

SLOW_PATTERN = "*" + "a" * 509 + "b"  # about 25 ms against the path below, and it never matches
SLOW_PATH = "a" * 1024


def test_match_paths_returns_owners_for_paths_that_are_not_ignored() -> None:
    rules = parse_codeowners("* @ada\n/src/ @grace\n")
    assert match_paths(["src/a.py", "uv.lock", "README.md"], ["*.lock"], rules, cpu_seconds=5) == {
        "src/a.py": ("@grace",),
        "README.md": ("@ada",),
    }


def test_match_paths_gives_up_when_matching_costs_too_much() -> None:
    # 200 slow rules x 20 paths is about 100 seconds of CPU. The limit is on real work, so the
    # call must stop near the limit however cheap each pattern looked when it was counted.
    rules = parse_codeowners("\n".join(f"{SLOW_PATTERN} @grace" for _ in range(200)))
    started = time.perf_counter()
    with pytest.raises(TimeoutError):
        match_paths([f"{SLOW_PATH}{i}" for i in range(20)], [], rules, cpu_seconds=0.2)
    assert time.perf_counter() - started < 2


async def test_suggest_reports_matching_that_takes_too_long(
    client: httpx.AsyncClient, bound: Team, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(handlers, "MATCH_CPU_SECONDS", 0.05)
    r = await client.post(
        SUGGEST,
        json=_body(
            paths=[f"{SLOW_PATH[:1000]}{i}" for i in range(20)],
            codeowners="\n".join(f"{SLOW_PATTERN} @grace-gh" for _ in range(50)),
        ),
        headers=auth(bound["ada"]["agent"]),
    )
    assert r.status_code == 400
    assert r.json()["detail"] == (
        "matching these patterns took too long; send fewer paths, or check the CODEOWNERS and"
        " policy files for very long wildcard patterns"
    )
    assert await _events(client, bound["ada"]["human"], "suggestion.made") == []


async def test_one_teammate_cannot_bury_another(client: httpx.AsyncClient, bound: Team) -> None:
    agent = bound["ada"]["agent"]
    for _ in range(12):
        sid = (await _suggest_ok(client, agent))["suggestion_id"]
        r = await client.post(
            RESOLVE,
            json={"suggestion_id": sid, "outcome": "declined", "reason": "wrong_person"},
            headers=auth(agent),
        )
        assert r.status_code == 200, r.text
    # Twelve declines by one person count as five, for her and for everyone else who asks.
    for who in ("ada", "linus"):
        out = await _suggest_ok(client, bound[who]["agent"])
        assert [(c["user"], c["score"]) for c in out["candidates"]] == [("grace", 0.5)], who
        assert out["candidates"][0]["reasons"][-1] == "earlier suggestions accepted 0 of 5 times"


# ---- answers that arrive together -----------------------------------------------------------


async def _live_and_rebuilt(services: Services) -> tuple[dict[str, Any], dict[str, Any]]:
    async with services.db.session() as session:
        live = await projections.suggestion_stats(session, "review")
        await projections.rebuild(session, EventStore(session))
        await session.commit()
        return live, await projections.suggestion_stats(session, "review")


async def test_two_answers_at_once_record_one(
    client: httpx.AsyncClient, bound: Team, services: Services
) -> None:
    # A retry after a timeout, or the human's CLI and their agent answering together.
    agent = auth(bound["ada"]["agent"])
    trials = 30
    for _ in range(trials):
        sid = (await _suggest_ok(client, bound["ada"]["agent"]))["suggestion_id"]
        answers = await asyncio.gather(
            client.post(
                RESOLVE,
                json={"suggestion_id": sid, "outcome": "changed", "chosen": "linus"},
                headers=agent,
            ),
            client.post(RESOLVE, json={"suggestion_id": sid, "outcome": "accepted"}, headers=agent),
        )
        assert sorted(r.status_code for r in answers) == [200, 400], [r.text for r in answers]
    resolved = await client.get(
        "/v1/events",
        params={"type": ["suggestion.resolved"], "limit": 500},
        headers=auth(bound["ada"]["human"]),
    )
    assert len(resolved.json()) == trials
    live, rebuilt = await _live_and_rebuilt(services)
    assert live == rebuilt
    assert sum(a for a, _ in live.values()) == trials  # one person was picked each time


async def test_answers_to_different_suggestions_at_once_all_count(
    client: httpx.AsyncClient, bound: Team, services: Services
) -> None:
    agent = auth(bound["ada"]["agent"])
    trials = 15
    for _ in range(trials):
        sids = [(await _suggest_ok(client, bound["ada"]["agent"]))["suggestion_id"] for _ in "ab"]
        answers = await asyncio.gather(
            *(
                client.post(
                    RESOLVE, json={"suggestion_id": sid, "outcome": "accepted"}, headers=agent
                )
                for sid in sids
            )
        )
        assert [r.status_code for r in answers] == [200, 200], [r.text for r in answers]
    live, rebuilt = await _live_and_rebuilt(services)
    assert live == rebuilt == {"grace": (2 * trials, 0)}


# ---- what the log keeps ---------------------------------------------------------------------


async def test_the_audit_record_keeps_file_sizes_not_file_text(
    client: httpx.AsyncClient, bound: Team
) -> None:
    # Every state-changing tool call is audited with its arguments. A CODEOWNERS file can be
    # 200000 characters and the log is append-only, so the audit keeps a size and a hash.
    codeowners = CODEOWNERS + "\n".join(f"/pkg{i}/ @grace-gh" for i in range(2000))
    policy = '[review]\nignore = ["*.lock"]\n'
    authors = {"linus@example.com": 3, "stranger@example.com": 1}
    out = await _suggest_ok(
        client, bound["ada"]["agent"], codeowners=codeowners, policy=policy, authors=authors
    )
    (called,) = await _events(client, bound["ada"]["human"], "tool.called")
    args = called["payload"]["arguments"]
    assert args["codeowners"] == {
        "chars": len(codeowners),
        "sha256": hashlib.sha256(codeowners.encode()).hexdigest(),
    }
    assert args["policy"] == {
        "chars": len(policy),
        "sha256": hashlib.sha256(policy.encode()).hexdigest(),
    }
    assert args["authors"] == {"count": 2}
    assert args["paths"] == ["src/api/auth.py"] and args["repo"] == "relayagents/relay"
    assert len(json.dumps(called)) < 2000
    # The inputs that explain the ranking live on the suggestion itself.
    (made,) = await _events(client, bound["ada"]["human"], "suggestion.made")
    assert made["payload"]["suggestion_id"] == out["suggestion_id"]
    assert made["payload"]["authors"] == authors


async def test_policy_off_leaves_only_the_audit_record(
    client: httpx.AsyncClient, bound: Team
) -> None:
    await _suggest_ok(
        client,
        bound["ada"]["agent"],
        policy='[review]\nmode = "off"\n',
        authors={"linus@example.com": 3},
    )
    human = bound["ada"]["human"]
    assert await _events(client, human, "suggestion.made") == []
    (called,) = await _events(client, human, "tool.called")
    assert called["payload"]["tool"] == "suggest"
    assert "linus@example.com" not in json.dumps(called)
    assert CODEOWNERS not in json.dumps(called)


async def test_suggestions_stay_out_of_recall(client: httpx.AsyncClient, bound: Team) -> None:
    # A suggestion is bookkeeping about a pull request, not something the team decided or did.
    # Indexed, its one-line summary would crowd real hits out of recall on every pull request.
    agent = auth(bound["ada"]["agent"])
    r = await client.post(
        f"{TOOLS_PREFIX}/report", json={"text": "Rotated the token signing key"}, headers=agent
    )
    assert r.status_code == 200, r.text
    for _ in range(3):
        await _suggest_ok(client, bound["ada"]["agent"], summary="Tighten token checks")
    r = await client.post(
        f"{TOOLS_PREFIX}/recall",
        json={"query": "token", "limit": 3, "kinds": ["event"]},
        headers=agent,
    )
    assert r.status_code == 200, r.text
    assert [h["text"] for h in r.json()["hits"]] == [
        "[report.posted] Rotated the token signing key"
    ]


async def test_a_large_repository_fits_the_budget(client: httpx.AsyncClient, bound: Team) -> None:
    # 1000 rules and 251 changed files is an ordinary monorepo pull request.
    out = await _suggest_ok(
        client,
        bound["ada"]["agent"],
        paths=[f"pkg{i}/src/index.ts" for i in range(251)],
        codeowners="\n".join(f"/pkg{i}/ @grace-gh" for i in range(1000)),
    )
    assert out["candidates"][0]["reasons"] == ["code owner of 251 of 251 changed files"]


async def test_suggest_reads_paths_the_way_git_quotes_them(
    client: httpx.AsyncClient, bound: Team
) -> None:
    # git prints a name with non-ASCII characters quoted, with octal escapes, unless told not to.
    out = await _suggest_ok(
        client,
        bound["ada"]["agent"],
        paths=['"docs/caf\\303\\251 \\"notes\\".md"', "README.md"],
        codeowners="/docs/ @grace-gh\n",
    )
    assert out["candidates"][0]["reasons"] == ["code owner of 1 of 2 changed files"]
    (made,) = await _events(client, bound["ada"]["human"], "suggestion.made")
    assert made["payload"]["paths"] == ['docs/café "notes".md', "README.md"]


@pytest.mark.parametrize("path", ['"docs/bad\\377.md"', '"line\\nbreak.md"', "x" * 600_001])
async def test_suggest_refuses_paths_it_cannot_read(
    client: httpx.AsyncClient, bound: Team, path: str
) -> None:
    r = await client.post(SUGGEST, json=_body(paths=[path]), headers=auth(bound["ada"]["agent"]))
    assert r.status_code == 422, r.text
