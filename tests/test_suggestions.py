"""Reviewer suggestions (ADR-0014): mapping identities, scoring, and the `suggest` tool."""

from __future__ import annotations

import hashlib
import json
import time
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from relayagents.core import suggestions
from relayagents.core.codeowners import parse_codeowners
from relayagents.core.events import SuggestionMade
from relayagents.core.models import UserRow
from relayagents.core.store import EventStore
from relayagents.core.suggestions import (
    files_owned,
    match_paths,
    resolve_identities,
    score_reviewers,
)
from relayagents.tools import handlers, schemas
from relayagents.tools.context import Services
from relayagents.tools.registry import _render_suggestion
from relayagents.tools.rest import TOOLS_PREFIX
from relayagents.tools.schemas import NeedsReview, ReviewerCandidate, SuggestOutput
from tests.conftest import auth

# ---- scoring --------------------------------------------------------------------------------


def test_score_reviewers_ranks_and_explains() -> None:
    out = score_reviewers(
        files_by_user={"ada": 4, "grace": 2},
        total_files=4,
        commits_by_user={"grace": 12, "linus": 6, "ada": 2},
        total_commits=20,
        exclude={"ada"},
    )
    assert [(s.user, s.score) for s in out] == [("grace", 1.1), ("linus", 0.3)]
    assert out[0].reasons == (
        "code owner of 2 of 4 changed files",
        "wrote 12 of the last 20 commits to these files",
    )
    assert out[1].reasons == ("wrote 6 of the last 20 commits to these files",)


def test_score_reviewers_requester_only_gives_no_candidates() -> None:
    assert (
        score_reviewers(
            files_by_user={"ada": 1},
            total_files=1,
            commits_by_user={"ada": 3},
            total_commits=3,
            exclude={"ada"},
        )
        == []
    )


def test_score_reviewers_breaks_ties_by_user_id() -> None:
    out = score_reviewers(
        files_by_user={"linus": 1, "grace": 1},
        total_files=1,
        commits_by_user={},
        total_commits=0,
        exclude={"ada"},
    )
    assert [(s.user, s.score) for s in out] == [("grace", 1.0), ("linus", 1.0)]


def test_score_reviewers_weights_change_the_order(monkeypatch: pytest.MonkeyPatch) -> None:
    def ranked() -> list[str]:
        out = score_reviewers(
            files_by_user={"grace": 1},
            total_files=1,
            commits_by_user={"linus": 9},
            total_commits=10,
            exclude={"ada"},
        )
        return [s.user for s in out]

    assert ranked() == ["grace", "linus"]
    monkeypatch.setattr(suggestions, "WEIGHT_OWNERSHIP", 0.5)
    assert ranked() == ["linus", "grace"]


def test_score_reviewers_without_paths_or_commits_is_empty() -> None:
    assert (
        score_reviewers(
            files_by_user={},
            total_files=0,
            commits_by_user={"grace": 0},
            total_commits=0,
            exclude={"ada"},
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
    # The noreply address is the same login as "@shared-gh", so it is not listed again.
    assert unmapped == ["@shared-gh", "pair@example.com"]


async def test_a_member_known_only_by_a_noreply_email_is_found(
    services: Services, team: dict[str, dict[str, str]]
) -> None:
    async with services.db.session() as session:
        grace = await session.get(UserRow, "grace")
        linus = await session.get(UserRow, "linus")
        assert grace is not None and linus is not None
        grace.email = "1234+Grace-GH@users.noreply.github.com"
        linus.github_login, linus.email = "linus-gh", "linus-gh@users.noreply.github.com"
        await session.commit()
        commits = ["1234+grace-gh@users.noreply.github.com", "linus-gh@users.noreply.github.com"]
        assert await resolve_identities(session, commits) == (
            dict(zip(commits, ["grace", "linus"], strict=True)),
            [],
        )
        # The address names a login, so claiming it takes that login from nobody.
        linus.email = "grace-gh@users.noreply.github.com"
        await session.commit()
        assert await resolve_identities(session, commits[:1]) == ({}, commits[:1])


async def test_resolve_identities_lists_an_unmapped_identity_once(
    services: Services, team: dict[str, dict[str, str]]
) -> None:
    # One stranger and one team, each spelled several ways. The handle is the form a person
    # reading the reply will recognise.
    identities = [
        "123+Stranger-GH@users.noreply.github.com",
        "stranger-gh@users.noreply.github.com",
        "@stranger-gh",
        "@RelayAgents/core",
        "@relayagents/core",
        "someone@example.com",
        "Someone@Example.com",
    ]
    async with services.db.session() as session:
        for order in (identities, identities[::-1]):
            assert await resolve_identities(session, order) == (
                {},
                ["@RelayAgents/core", "@stranger-gh", "Someone@Example.com"],
            )


async def test_resolve_identities_with_nobody_bound(
    services: Services, team: dict[str, dict[str, str]]
) -> None:
    async with services.db.session() as session:
        assert await resolve_identities(session, ["@grace-gh", ""]) == ({}, ["@grace-gh"])


# ---- the tools ------------------------------------------------------------------------------

CODEOWNERS = "*  @ada-gh\n/src/api/  @grace-gh @relayagents/core\n"
SUGGEST = f"{TOOLS_PREFIX}/suggest"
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
    assert made["id"] == out["event_id"]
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
        "event_id": None,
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
        authors={"linus@example.com": 3},
    )
    assert out["needs_review"] == {
        "value": False,
        "reason": "every changed file is on the ignore list",
    }
    assert out["candidates"] == [] and out["event_id"]
    # Nothing was ranked, so there is no reason to keep whose commits these were.
    (made,) = await _events(client, bound["ada"]["human"], "suggestion.made")
    assert made["payload"]["authors"] == {}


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
    assert out["candidates"] == [] and out["unmapped"] == [] and out["event_id"]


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


async def test_suggest_counts_and_lists_nobody_twice(
    client: httpx.AsyncClient, bound: Team, services: Services
) -> None:
    await _bind(services, "grace", email="grace@example.com")
    out = await _suggest_ok(
        client,
        bound["ada"]["agent"],
        codeowners=(
            "* @grace-gh @grace-gh @Grace-GH grace@example.com"
            " @relayagents/core @RelayAgents/Core @stranger-gh\n"
        ),
        authors={"stranger-gh@users.noreply.github.com": 1, "Grace@example.com": 1},
    )
    assert [(c["user"], c["score"], c["reasons"]) for c in out["candidates"]] == [
        (
            "grace",
            1.5,
            ["code owner of 1 of 1 changed files", "wrote 1 of the last 2 commits to these files"],
        )
    ]
    assert out["unmapped"] == ["@relayagents/core", "@stranger-gh"]
    (made,) = await _events(client, bound["ada"]["human"], "suggestion.made")
    assert [c["user"] for c in made["payload"]["candidates"]] == ["grace"]
    assert made["payload"]["unmapped"] == out["unmapped"]


@pytest.mark.parametrize("stored", ["grace-gh; id", "grace-gh\n", "$(id)", "-R", ""])
async def test_suggest_never_returns_a_login_github_could_not_have_issued(
    client: httpx.AsyncClient, bound: Team, services: Services, stored: str
) -> None:
    # The skill has agents put this value in a `gh` command. It is checked when it is set, but a
    # row written before that check may hold anything.
    async with services.db.session() as session:
        grace = await session.get(UserRow, "grace")
        assert grace is not None
        grace.github_login, grace.email = stored, "grace@example.com"
        await session.commit()
    out = await _suggest_ok(client, bound["ada"]["agent"], codeowners="* grace@example.com\n")
    assert [(c["user"], c["github_login"]) for c in out["candidates"]] == [("grace", None)]


async def test_suggest_never_returns_a_login_two_members_claim(
    client: httpx.AsyncClient, services: Services, bound: Team
) -> None:
    # Review of #69: Linus was matched by email and came back with a login that Grace claims too,
    # so the review request could have gone to the wrong person.
    await _bind(services, "linus", github_login="Grace-GH")
    out = await _suggest_ok(
        client, bound["ada"]["agent"], codeowners=None, authors={"linus@example.com": 1}
    )
    assert [(c["user"], c["github_login"]) for c in out["candidates"]] == [("linus", None)]


async def test_suggest_never_offers_the_pull_requests_author(
    client: httpx.AsyncClient, services: Services, bound: Team
) -> None:
    # Review of #69: only the person asking was left out, so asking about someone else's pull
    # request could offer its author, whom GitHub refuses as a reviewer.
    async def offered(**extra: Any) -> list[str]:
        out = await _suggest_ok(
            client,
            bound["ada"]["agent"],
            codeowners="*  @ada-gh @grace-gh\n",
            authors={"linus@example.com": 1},
            **extra,
        )
        return [c["user"] for c in out["candidates"]]

    assert await offered() == ["grace", "linus"]
    assert await offered(pr_author="Grace-GH") == ["linus"]
    # Relay cannot tell who a bot or a stranger is; they are not candidates anyway.
    for unknown in ("app/dependabot", "stranger"):
        assert await offered(pr_author=unknown) == ["grace", "linus"]
    async with services.db.session() as session:
        made = await EventStore(session).query(types=["suggestion.made"], limit=10)
    said = [e.payload.pr_author for e in made if isinstance(e.payload, SuggestionMade)]
    assert sorted(said, key=str) == ["Grace-GH", None, "app/dependabot", "stranger"]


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


async def test_suggest_caps_the_total_size_of_paths(client: httpx.AsyncClient, bound: Team) -> None:
    # 400 paths of 500 characters are 200000, the limit; each of them is well under its own.
    paths = [f"{i:03d}/" + "a" * 496 for i in range(400)]
    await _suggest_ok(client, bound["ada"]["agent"], paths=paths)
    r = await client.post(
        SUGGEST, json=_body(paths=[*paths, "b"]), headers=auth(bound["ada"]["agent"])
    )
    assert r.status_code == 422, r.text
    assert r.json()["detail"][0]["msg"] == (
        "Value error, paths are 200001 characters in total; send at most 200000"
    )
    assert len(await _events(client, bound["ada"]["human"], "suggestion.made")) == 1


def test_oversized_paths_are_refused_before_any_are_read(monkeypatch: pytest.MonkeyPatch) -> None:
    # A path repeated for megabytes is still one path, so the count alone never refused it, and
    # reading it stopped the server for seconds.
    def unreachable(name: str) -> str:
        raise AssertionError(f"read {name!r}")

    monkeypatch.setattr(schemas, "_git_unquote", unreachable)
    with pytest.raises(ValidationError, match="send at most 200000"):
        schemas.SuggestInput(repo="relayagents/relay", paths=["src/a.py\n" * 50_000] * 50)


# ---- matching cost --------------------------------------------------------------------------


class CountingDict(dict[str, str]):
    lookups = 0

    def __contains__(self, key: object) -> bool:
        self.lookups += 1
        return super().__contains__(key)

    def __getitem__(self, key: str) -> str:
        self.lookups += 1
        return super().__getitem__(key)

    def get(self, key: str, default: Any = None) -> Any:
        self.lookups += 1
        return super().get(key, default)


def test_owner_work_does_not_grow_with_owners_times_paths() -> None:
    # 5000 owners on one rule and 5000 files. Looking every owner up again for every file would
    # be 25 million lookups; each distinct rule's owners are looked up once.
    names = tuple(f"@user-{i}" for i in range(5000))
    owners = {f"src/f{i}.py": names for i in range(5000)}
    mapped = CountingDict({name: f"user-{i % 7}" for i, name in enumerate(names)})
    assert files_owned(owners, mapped) == {f"user-{i}": 5000 for i in range(7)}
    assert mapped.lookups <= 2 * len(names)


def test_a_rule_of_thousands_of_owners_over_thousands_of_paths_is_quick() -> None:
    text = "* " + " ".join(f"@user-{i}" for i in range(5000)) + "\n"
    started = time.perf_counter()
    owners = match_paths(
        [f"src/f{i}.py" for i in range(5000)], [], parse_codeowners(text), cpu_seconds=5
    )
    owned = files_owned(owners, {f"@user-{i}": "grace" for i in range(5000)})
    assert owned == {"grace": 5000}
    assert time.perf_counter() - started < 2


def test_files_owned_counts_a_person_once_per_file() -> None:
    owners = {
        "a.py": ("@grace-gh", "grace@example.com", "@nobody"),
        "b.py": ("@grace-gh", "grace@example.com", "@nobody"),
        "c.py": ("@linus-gh", "@grace-gh"),
        "d.py": (),
    }
    mapped = {"@grace-gh": "grace", "grace@example.com": "grace", "@linus-gh": "linus"}
    assert files_owned(owners, mapped) == {"grace": 3, "linus": 1}


SLOW_PATTERN = "*" + "a" * 509 + "b"  # about 25 ms against the path below, and it never matches
SLOW_PATH = "a" * 1024


def test_match_paths_returns_owners_for_paths_that_are_not_ignored() -> None:
    rules = parse_codeowners("* @ada\n/src/ @grace\n")
    paths = ["src/a.py", "uv.lock", "docs/a/b.md", "README.md"]
    assert match_paths(paths, ["*.lock", "docs/"], rules, cpu_seconds=5) == {
        "src/a.py": ("@grace",),
        "README.md": ("@ada",),
    }
    assert "uv.lock" in match_paths(paths, [], rules, cpu_seconds=5)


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
    assert made["id"] == out["event_id"]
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


def test_candidates_are_ranked_before_their_scores_are_rounded() -> None:
    ranked = score_reviewers(
        files_by_user={},
        total_files=0,
        commits_by_user={"ada": 1, "grace": 1001, "linus": 1002},
        total_commits=10_000,
        exclude={"mallory"},
    )
    assert [s.user for s in ranked] == ["linus", "grace", "ada"]


def test_the_cli_shows_everything_an_agent_needs_to_act_on() -> None:
    def shown(**changes: Any) -> str:
        reply = SuggestOutput(
            event_id="evt_1",
            needs_review=NeedsReview(value=True, reason="changed files outside the ignore list"),
            candidates=[],
            unmapped=[],
            request_via="github",
        )
        return _render_suggestion(reply.model_copy(update=changes))

    grace = ReviewerCandidate(user="grace", github_login="grace-gh", score=1.5, reasons=["a", "b"])
    linus = ReviewerCandidate(user="linus", github_login=None, score=0.25, reasons=["c"])
    assert shown(candidates=[grace, linus], unmapped=["@org/core"]).splitlines() == [
        "review needed: changed files outside the ignore list",
        "1.500  grace (GitHub: grace-gh)  a; b",
        "0.250  linus (GitHub login unknown)  c",
        "not matched to one teammate: @org/core",
        "request the review through github (evt_1)",
    ]
    assert shown(unmapped=["@org/core"]).splitlines() == [
        "review needed: changed files outside the ignore list",
        "nobody to suggest",
        "not matched to one teammate: @org/core",
    ]
    off = NeedsReview(value=False, reason="suggestions are off in this repository")
    assert shown(needs_review=off, event_id=None) == (
        "no review needed: suggestions are off in this repository"
    )
