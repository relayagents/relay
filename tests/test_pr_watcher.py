"""The pull request watcher: polls, the event log, replay, Slack messages, standups and digests."""

from __future__ import annotations

import asyncio
import tracemalloc
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from arq.worker import Function
from pydantic import SecretStr
from sqlalchemy import update
from structlog.testing import capture_logs

from relayagents.connectors.github.watcher import RateLimitError
from relayagents.core.events import (
    Actor,
    DigestPosted,
    Event,
    OverlapDetected,
    PullSnapshot,
    StandupPosted,
)
from relayagents.core.models import OverlapRow, PullCursorRow, PullRequestRow, UserRow
from relayagents.core.projections import open_pulls, rebuild
from relayagents.core.protocols import PullRequest, RepositoryChanges
from relayagents.core.repo_policy import parse_policy
from relayagents.core.store import EventStore
from relayagents.workers import watcher
from relayagents.workers.digest import post_digest
from relayagents.workers.main import WorkerSettings
from relayagents.workers.standup import gather
from relayagents.workers.watcher import (
    WatchSettings,
    poll,
    poll_repository,
    schedule_polls,
    snapshot,
)

START = datetime.now(UTC) - timedelta(minutes=1)
REPO = "org/project"
GITHUB = Actor.system("relay.github")


def minute(offset: int) -> datetime:
    return START + timedelta(minutes=offset)


def pull(number: int, author: str, *paths: str, created: int = 1, **changes: Any) -> PullRequest:
    return PullRequest(
        number=number,
        author=author,
        title=f"Fix {number}",
        draft=False,
        paths=list(paths),
        created_at=minute(created),
        updated_at=minute(created),
    ).model_copy(update=changes)


def closed(number: int, author: str, at: int, *, merged: bool = False) -> PullRequest:
    """What the adapter returns for a closed pull request: its files are not read."""
    when = {"closed_at": minute(at), "merged_at": minute(at) if merged else None}
    return pull(number, author, paths=None, updated_at=minute(at), **when)


class Host:
    def __init__(self, *pulls: PullRequest, policy: str | None = None) -> None:
        self.batch = RepositoryChanges(pulls=list(pulls), policy=parse_policy(policy))
        self.since: datetime | None = None

    async def changes(self, repo: str, since: datetime | None) -> RepositoryChanges:
        self.since = since
        return self.batch


class RacingHost(Host):
    """Holds every poll until all of them have read the same cursor."""

    def __init__(self, *pulls: PullRequest, polls: int) -> None:
        super().__init__(*pulls)
        self.ready = asyncio.Barrier(polls)

    async def changes(self, repo: str, since: datetime | None) -> RepositoryChanges:
        await self.ready.wait()
        return self.batch


async def bind(services, **logins: str) -> None:
    async with services.db.session() as session:
        for user, login in logins.items():
            await session.execute(
                update(UserRow).where(UserRow.id == user).values(github_login=login)
            )
        await session.commit()


@pytest.fixture
async def members(services, team):
    await bind(services, ada="ada-gh", grace="grace-gh", linus="linus-gh")
    return team


async def events(services) -> list[Event]:
    async with services.db.session() as session:
        return [e for e in await EventStore(session).query() if e.source == "github"]


async def types(services) -> list[str]:
    return [e.type for e in await events(services)]


async def standup(services, user: str, now: datetime):
    async with services.db.session() as session:
        return await gather(session, user, now=now)


async def replay(services) -> None:
    async with services.db.session() as session:
        await rebuild(session, EventStore(session))
        await session.commit()


async def open_paths(services) -> dict[int, list[str]]:
    async with services.db.session() as session:
        return {n: p.paths for n, p in (await open_pulls(session, REPO)).items()}


# ---- What a poll records ----------------------------------------------------------------------


async def test_a_pull_request_from_draft_to_merged(services, members) -> None:
    await poll(services, Host(pull(1, "Ada-GH", "src/x", created=-500)), REPO, now=START)
    assert not await events(services)  # the first poll is a silent baseline

    draft = Host(pull(2, "grace-gh", "src/x", draft=True))
    await poll(services, draft, REPO.upper(), now=minute(5))
    assert draft.since == minute(-1)  # one minute of overlap for clock skew
    assert await types(services) == ["pr.updated", "overlap.detected"]
    assert not (await standup(services, "grace", minute(6))).doing

    await poll(services, Host(pull(2, "grace-gh", "src/x")), REPO, now=minute(10))
    doing = (await standup(services, "grace", minute(11))).doing
    assert len(doing) == 1 and doing[0].startswith("org/project#2 Fix 2 [evt_")

    end = Host(closed(2, "grace-gh", 12, merged=True), closed(1, "ada-gh", 12))
    await poll(services, end, REPO, now=minute(15))
    await poll(services, end, REPO, now=minute(20))  # the overlap window reads them again
    await replay(services)
    observed = await events(services)
    assert [e.type for e in observed][2:] == ["pr.opened", "pr.merged", "pr.closed"]
    assert await open_paths(services) == {}
    done = await standup(services, "grace", minute(21))
    assert not done.doing and len(done.done) == 1
    assert done.cited_event_ids == [observed[3].id]
    assert not (await standup(services, "ada", minute(21))).done


async def test_existing_and_older_pull_requests_are_not_backfilled(services, members) -> None:
    first = pull(1, "ada-gh", "src/x", created=-500)
    second = pull(2, "grace-gh", "src/x", created=-100)
    await poll(services, Host(first, second), REPO, now=START)
    before_watch = closed(3, "user", -10)
    await poll(services, Host(first, second, before_watch), REPO, now=minute(5))
    assert not await events(services)
    grown = pull(1, "ada-gh", "src/x", "new", created=-500)
    await poll(services, Host(grown), REPO, now=minute(10))
    assert await types(services) == ["pr.updated"]
    assert not services.chat.dms  # they shared src/x before Relay watched


async def test_a_pull_request_closed_in_the_second_watching_began(services, members) -> None:
    # GitHub's times have no fraction, so this one seems to have closed before Relay started. It was
    # open then, and must not stay open forever.
    start = START.replace(microsecond=500_000)
    await poll(services, Host(pull(1, "ada-gh", "src/x", created=-5)), REPO, now=start)
    when = start.replace(microsecond=0)
    gone = closed(1, "ada-gh", 0).model_copy(update={"closed_at": when, "updated_at": when})
    await poll(services, Host(gone), REPO, now=minute(5))
    assert await types(services) == ["pr.closed"] and not await open_paths(services)
    await poll(services, Host(gone), REPO, now=minute(6))
    assert await types(services) == ["pr.closed"]


async def test_reopening_and_going_back_to_draft(services, members) -> None:
    await poll(services, Host(), REPO, now=START)
    steps = [
        (pull(1, "ada-gh", "x"), 1),
        (closed(1, "ada-gh", 2), 0),
        (pull(1, "ada-gh", "x", updated_at=minute(3)), 1),
        (pull(1, "ada-gh", "x", updated_at=minute(4), draft=True), 0),
    ]
    for n, (pr, doing) in enumerate(steps, 1):
        await poll(services, Host(pr), REPO, now=minute(n))
        assert len((await standup(services, "ada", minute(n + 1))).doing) == doing
    assert await types(services) == ["pr.opened", "pr.closed", "pr.opened", "pr.updated"]


async def test_opened_and_merged_between_two_polls(services, members) -> None:
    await poll(services, Host(), REPO, now=START)
    await poll(services, Host(closed(3, "ada-gh", 3, merged=True)), REPO, now=minute(5))
    assert await types(services) == ["pr.opened", "pr.merged"]
    draft = await standup(services, "ada", minute(6))
    assert not draft.doing and len(draft.done) == 1


@pytest.mark.parametrize(
    "pr, recorded",
    [
        # Closed when watching began, or it would be in the baseline, so it was reopened.
        (pull(1, "ada-gh", "x", created=-5), "pr.opened"),
        (pull(1, "ada-gh", "x", created=-5, draft=True), "pr.updated"),
        (
            closed(1, "ada-gh", 3, merged=True).model_copy(update={"created_at": minute(-5)}),
            "pr.merged",
        ),
        (closed(1, "ada-gh", 3).model_copy(update={"draft": True}), "pr.closed"),
    ],
)
async def test_how_an_unknown_pull_request_is_recorded(services, members, pr, recorded) -> None:
    await poll(services, Host(), REPO, now=START)
    await poll(services, Host(pr), REPO, now=minute(5))
    assert await types(services) == [recorded]


async def test_an_outdated_answer_changes_nothing(services, members) -> None:
    """GitHub may serve an older copy, and a slow poll may finish after a newer one."""
    await poll(services, Host(), REPO, now=START)

    class SlowHost(Host):
        async def changes(self, repo: str, since: datetime | None) -> RepositoryChanges:
            await poll(services, Host(pull(1, "ada-gh", "new")), REPO, now=minute(6))
            return self.batch

    await poll(services, SlowHost(pull(1, "ada-gh", "slow")), REPO, now=minute(5))
    await poll(services, Host(pull(1, "ada-gh", "old", created=0)), REPO, now=minute(7))
    assert await open_paths(services) == {1: ["new"]}
    assert await types(services) == ["pr.opened"]


async def test_replay_rebuilds_the_projections_from_nothing(services, members) -> None:
    await poll(services, Host(), REPO, now=START)
    await poll(services, Host(pull(1, "ada-gh", "x")), REPO, now=minute(5))
    async with services.db.session() as session:
        await session.execute(update(PullRequestRow).values(number=7))
        session.add(OverlapRow(repo=REPO, first=1, second=2, event_id="evt_x"))
        await session.commit()
    await replay(services)
    assert await open_paths(services) == {1: ["x"]}
    async with services.db.session() as session:
        assert await session.get(PullRequestRow, (REPO, 7)) is None
        assert await session.get(OverlapRow, (REPO, 1, 2)) is None


async def test_unread_files_keep_the_last_known_paths(services, members) -> None:
    await poll(services, Host(pull(1, "ada-gh", "a", created=-9)), REPO, now=START)
    await poll(services, Host(pull(2, "ada-gh", "b")), REPO, now=minute(5))
    unread = [pull(n, "ada-gh", paths=None, updated_at=minute(6)) for n in (1, 2, 3)]
    await poll(services, Host(*unread), REPO, now=minute(10))
    assert await open_paths(services) == {1: ["a"], 2: ["b"], 3: []}
    assert await types(services) == ["pr.opened", "pr.opened"]  # 2, then 3
    await poll(services, Host(closed(2, "ada-gh", 11)), REPO, now=minute(15))
    last = (await events(services))[-1].payload
    assert isinstance(last, PullSnapshot) and last.paths == ["b"]


async def test_a_failed_poll_changes_nothing_and_the_next_one_catches_up(
    services, members, monkeypatch
) -> None:
    await poll(services, Host(), REPO, now=START)
    host = Host(pull(1, "ada-gh", "x"), pull(2, "grace-gh", "x"))
    with monkeypatch.context() as patch:
        patch.setattr(watcher, "new_overlaps", lambda *_: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            await poll(services, host, REPO, now=minute(5))
    assert not await events(services) and not services.chat.dms
    await poll(services, host, REPO, now=minute(10))
    assert host.since == minute(-1)
    assert await types(services) == ["pr.opened", "pr.opened", "overlap.detected"]


# ---- Who it is about --------------------------------------------------------------------------


async def test_events_name_the_login_and_reading_finds_the_person(services, members) -> None:
    """Anyone can type any GitHub login into their profile, so the log never says a teammate did
    this. Correcting a binding corrects what is shown."""
    await poll(services, Host(), REPO, now=START)
    pulls = (closed(1, "ada-gh", 2, merged=True), closed(2, "stranger", 2, merged=True))
    await poll(services, Host(*pulls), REPO, now=minute(5))
    assert all(e.actor == GITHUB for e in await events(services))
    assert len((await standup(services, "ada", minute(6))).done) == 1

    async def shipped() -> list[str]:
        await post_digest(services, now=minute(30))
        text = services.chat.posts[-1]["text"]
        return [line for line in text.splitlines() if line.startswith("•")]

    assert await shipped() == ["• org/project#1 Fix 1 (ada)", "• org/project#2 Fix 2 (stranger)"]
    await bind(services, ada="other", linus="ada-gh")
    assert not (await standup(services, "ada", minute(6))).done
    assert len((await standup(services, "linus", minute(6))).done) == 1
    assert (await shipped())[0] == "• org/project#1 Fix 1 (linus)"


@pytest.mark.parametrize("opened", ["within the window", "before it"])
async def test_the_digest_shows_a_pull_request_once(services, members, opened: str) -> None:
    """A standup said it was open, or merged. What happened since then counts."""
    await poll(services, Host(), REPO, now=START)
    await poll(services, Host(pull(1, "ada-gh", "a"), pull(2, "ada-gh", "b")), REPO, now=minute(1))
    end = Host(closed(1, "ada-gh", 3, merged=True), closed(2, "ada-gh", 3))
    for n, host in ((2, Host()), (4, end)):
        await poll(services, host, REPO, now=minute(n))
        said = await standup(services, "ada", minute(n))
        posted = StandupPosted(
            user_id="ada",
            mode="auto",
            done=said.done,
            doing=said.doing,
            cited_event_ids=said.cited_event_ids,
        )
        async with services.db.session() as session:
            event = Event.new(posted, actor=Actor.human("ada"), source="api", ts=minute(n))
            await EventStore(session).append(event)
            await session.commit()
    a_day = timedelta(hours=24)
    window_end = minute(1) + a_day + timedelta(seconds=0 if opened == "within the window" else 1)
    await post_digest(services, now=window_end)
    text = services.chat.posts[-1]["text"]
    assert [x for x in text.splitlines() if x.startswith("•")] == ["• org/project#1 Fix 1 (ada)"]


async def test_the_digest_corrects_a_standup_posted_long_after_it_was_drafted(
    services, members
) -> None:
    await poll(services, Host(), REPO, now=START)
    await poll(services, Host(pull(1, "ada-gh", "a")), REPO, now=minute(1))
    said = await standup(services, "ada", minute(2))
    await poll(services, Host(closed(1, "ada-gh", 3, merged=True)), REPO, now=minute(3))
    posted = StandupPosted(
        user_id="ada", mode="draft", doing=said.doing, cited_event_ids=said.cited_event_ids
    )
    async with services.db.session() as session:
        event = Event.new(posted, actor=Actor.human("ada"), source="api", ts=minute(5))
        await EventStore(session).append(event)
        await session.commit()
    digest = await post_digest(services, now=minute(4) + timedelta(hours=24))
    assert said.doing and isinstance(digest.payload, DigestPosted)
    assert digest.payload.quiet  # the digest before this one said it was merged


async def test_a_login_two_members_claim_belongs_to_nobody(services, members) -> None:
    await bind(services, linus="ADA-gh")
    await poll(services, Host(), REPO, now=START)
    host = Host(pull(1, "ada-gh", "x"), pull(2, "grace-gh", "x"))
    await poll(services, host, REPO, now=minute(5))
    assert [m["user_id"] for m in services.chat.dms] == ["grace"]
    for user in ("ada", "linus"):
        assert not (await standup(services, user, minute(6))).doing


async def test_pull_requests_stay_out_of_recall(services, members) -> None:
    """On a public repository a stranger writes the title, and recall feeds teammates' agents."""
    await poll(services, Host(), REPO, now=START)
    title = "zebra " * 100
    await poll(services, Host(pull(1, "stranger", "x", title=title)), REPO, now=minute(1))
    await poll(services, Host(pull(1, "stranger", "y", title=title)), REPO, now=minute(2))
    await poll(services, Host(closed(2, "stranger", 3, merged=True)), REPO, now=minute(3))
    last = closed(1, "stranger", 4).model_copy(update={"title": title})
    await poll(services, Host(last), REPO, now=minute(4))
    assert set(await types(services)) == {"pr.opened", "pr.updated", "pr.merged", "pr.closed"}
    async with services.db.session() as session:
        store = EventStore(session)
        assert not await store.keyword_search("zebra") and not await store.keyword_search("fix")
    for event in await events(services):
        assert isinstance(event.payload, PullSnapshot) and len(event.payload.title) <= 200


async def test_text_from_github_is_inert_in_slack(services, members) -> None:
    title = "<!channel>\n*Blocked* @everyone ```"
    await poll(services, Host(), REPO, now=START)
    await poll(
        services,
        Host(
            pull(1, "ada-gh", "a`<!here>\n.py", title=title),
            pull(2, "<@U1>", "a`<!here>\n.py"),
            closed(3, "ada-gh", 2, merged=True).model_copy(update={"title": title}),
            closed(4, "<@U1>", 2, merged=True).model_copy(update={"title": title}),
        ),
        REPO,
        now=minute(5),
    )
    draft = await standup(services, "ada", minute(6))
    await post_digest(services, now=minute(30))
    shown = [
        *draft.doing,
        *draft.done,
        services.chat.posts[-1]["text"],
        services.chat.dms[0]["text"],
    ]
    assert len(shown) == 4
    for text in shown:
        assert "<!" not in text and "<@" not in text and "@everyone" not in text
        assert "```" not in text and "\n*Blocked*" not in text and "\n.py" not in text


# ---- Telling authors --------------------------------------------------------------------------


async def test_each_author_gets_one_message_with_every_new_overlap(services, members) -> None:
    await poll(services, Host(pull(1, "ada-gh", "a", "b", "c", "d", "e")), REPO, now=START)
    host = Host(
        pull(2, "grace-gh", "a", "b", "c", "d", "e"),
        pull(3, "linus-gh", "a"),
        pull(4, "ada-gh", "z"),
        pull(5, "grace-gh", "z"),
        pull(6, "stranger", "z"),
    )
    await poll(services, host, REPO, now=minute(5))
    sent = {m["user_id"]: m["text"] for m in services.chat.dms}
    assert len(services.chat.dms) == 3 and set(sent) == {"ada", "grace", "linus"}
    link = "<https://github.com/org/project/pull/{0}|#{0}>"
    assert sent["ada"].splitlines()[1:] == [
        f"• your #1 and {link.format(2)} by grace-gh: `a`, `b`, `c` and 2 more",
        f"• your #1 and {link.format(3)} by linus-gh: `a`",
        f"• your #4 and {link.format(5)} by grace-gh: `z`",
        f"• your #4 and {link.format(6)} by stranger: `z`",
    ]
    assert sent["linus"].splitlines()[1:] == [
        f"• your #3 and {link.format(1)} by ada-gh: `a`",
        f"• your #3 and {link.format(2)} by grace-gh: `a`",
    ]


async def test_a_message_lists_five_overlaps_and_counts_the_rest(services, members) -> None:
    await poll(services, Host(pull(1, "ada-gh", "x")), REPO, now=START)
    await poll(
        services, Host(*(pull(n, f"stranger{n}", "x") for n in range(2, 9))), REPO, now=minute(5)
    )
    (message,) = services.chat.dms
    lines = message["text"].splitlines()
    assert len(lines) == 7 and lines[-1] == "…and 2 more."


async def test_a_pair_is_announced_once(services, members) -> None:
    await poll(services, Host(pull(1, "ada-gh", "x")), REPO, now=START)
    for n, path in enumerate(["x", "other", "x"], 1):
        await poll(services, Host(pull(2, "grace-gh", path)), REPO, now=minute(n))
        await replay(services)
    assert (await types(services)).count("overlap.detected") == 1
    assert sorted(m["user_id"] for m in services.chat.dms) == ["ada", "grace"]


async def test_only_open_pull_requests_of_one_repository_overlap(services, members) -> None:
    for repo, n in ((REPO, 1), ("org/other", 3)):
        await poll(services, Host(), repo, now=START)
        await poll(services, Host(pull(n, "ada-gh", "x")), repo, now=minute(1))
    await poll(
        services, Host(closed(1, "ada-gh", 2), pull(2, "grace-gh", "x")), REPO, now=minute(5)
    )
    assert "overlap.detected" not in await types(services)


async def test_one_authors_pull_requests_do_not_overlap(services, members) -> None:
    await poll(services, Host(), REPO, now=START)
    host = Host(pull(1, "stranger", "x"), pull(2, "STRANGER", "x"))
    await poll(services, host, REPO, now=minute(5))
    assert await types(services) == ["pr.opened", "pr.opened"]


async def test_a_failed_message_is_not_repeated_and_does_not_stop_the_next(
    services, members
) -> None:
    await poll(services, Host(), REPO, now=START)
    host = Host(pull(1, "ada-gh", "x"), pull(2, "grace-gh", "x"))
    services.chat.dm = AsyncMock(side_effect=[TimeoutError(), None])  # Slack may have the first
    await poll(services, host, REPO, now=minute(5))
    await poll(services, host, REPO, now=minute(10))
    assert [c.args[0] for c in services.chat.dm.await_args_list] == ["ada", "grace"]


async def test_a_crash_before_the_messages_loses_them_and_repeats_nothing(
    services, members
) -> None:
    await poll(services, Host(), REPO, now=START)
    host = Host(pull(1, "ada-gh", "x"), pull(2, "grace-gh", "x"))
    services.chat.dm = AsyncMock(side_effect=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await poll(services, host, REPO, now=minute(5))
    assert (await types(services)).count("overlap.detected") == 1  # committed first
    services.chat.dm = AsyncMock()
    await replay(services)
    await poll(services, host, REPO, now=minute(10))
    services.chat.dm.assert_not_awaited()


async def test_without_slack_the_overlap_is_still_recorded(services, members) -> None:
    services.chat = None
    await poll(services, Host(), REPO, now=START)
    host = Host(pull(1, "ada-gh", "x"), pull(2, "grace-gh", "x"))
    with capture_logs() as logs:
        await poll(services, host, REPO, now=minute(5))
    assert (await types(services)).count("overlap.detected") == 1 and not logs


async def test_concurrent_polls_announce_once(services, members) -> None:
    await poll(services, Host(), REPO, now=START)
    host = RacingHost(pull(1, "ada-gh", "x"), pull(2, "grace-gh", "x"), polls=3)
    await asyncio.gather(*(poll(services, host, REPO, now=minute(5)) for _ in range(3)))
    assert await types(services) == ["pr.opened", "pr.opened", "overlap.detected"]
    assert len(services.chat.dms) == 2


async def test_simultaneous_first_polls_are_silent(services, members) -> None:
    host = RacingHost(pull(1, "ada-gh", "x"), pull(2, "grace-gh", "x"), polls=2)
    await asyncio.gather(*(poll(services, host, REPO, now=minute(5)) for _ in range(2)))
    assert not await events(services) and not services.chat.dms


# ---- Repository policy ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "policy, shared",
    [
        (None, ["src/x"]),  # lockfiles never count by default
        ('[overlap]\nmode = "off"', None),
        ('[overlap]\nignore = ["src/"]', ["web/yarn.lock"]),  # the list replaces the default
        ("[overlap]\nignore = []", ["src/x", "web/yarn.lock"]),
        ('[overlap]\nignore = ["src/", "*.lock"]', None),
    ],
)
async def test_policy_decides_what_counts(services, members, policy, shared) -> None:
    await poll(services, Host(), REPO, now=START)
    pulls = [pull(n, who, "src/x", "web/yarn.lock") for n, who in ((1, "ada-gh"), (2, "grace-gh"))]
    await poll(services, Host(*pulls, policy=policy), REPO, now=minute(5))
    found = [e.payload for e in await events(services) if isinstance(e.payload, OverlapDetected)]
    assert [p.paths for p in found] == ([shared] if shared else [])
    assert len(services.chat.dms) == (2 if shared else 0)


async def test_an_ignored_overlap_does_not_hide_a_real_one(services, members) -> None:
    await poll(services, Host(pull(1, "ada-gh", "uv.lock", "x")), REPO, now=START)
    await poll(services, Host(pull(2, "grace-gh", "uv.lock")), REPO, now=minute(1))
    assert not services.chat.dms
    await poll(services, Host(pull(2, "grace-gh", "uv.lock", "x")), REPO, now=minute(2))
    assert len(services.chat.dms) == 2


async def test_an_invalid_policy_stops_messages_and_nothing_else(services, members) -> None:
    await poll(services, Host(), REPO, now=START)
    host = Host(pull(1, "ada-gh", "x"), pull(2, "grace-gh", "x"))
    host.batch.policy = None
    await poll(services, host, REPO, now=minute(5))
    assert await types(services) == ["pr.opened", "pr.opened"]
    assert not services.chat.dms
    async with services.db.session() as session:
        cursor = await session.get(PullCursorRow, REPO)
        assert cursor and cursor.checked_at == minute(5)


def test_an_ignored_file_that_every_pull_request_changes_costs_little(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 600 pull requests make 179700 pairs, and pairs kept for an ignored file took 70 MB.
    after = {n: snapshot(REPO, pull(n, f"user{n}", "uv.lock", f"src/{n}")) for n in range(600)}
    after[1].paths.append("src/2")
    policy = parse_policy('[overlap]\nignore = ["uv.lock"]').overlap
    match = Mock(wraps=watcher.match_paths)
    monkeypatch.setattr(watcher, "match_paths", match)
    tracemalloc.start()
    try:
        found = watcher.new_overlaps({}, after, set(after), policy)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert [(o.first, o.second, o.paths) for o in found] == [(1, 2, ["src/2"])]
    assert peak < 2_000_000
    assert match.call_args.args[0] == ["src/2", "uv.lock"]  # not the files of one pull request


async def test_patterns_too_slow_to_match_do_not_stop_the_repository(
    services, members, monkeypatch
) -> None:
    """The same files would be too slow at every poll, so failing here would never end."""
    await poll(services, Host(), REPO, now=START)
    monkeypatch.setattr(watcher, "MATCH_CPU_SECONDS", -1)
    host = Host(pull(1, "ada-gh", "x"), pull(2, "grace-gh", "x"))
    with capture_logs() as logs:
        await poll(services, host, REPO, now=minute(5))
    assert await types(services) == ["pr.opened", "pr.opened"]
    assert [entry["event"] for entry in logs] == ["watcher.overlap_skipped"]
    await poll(services, host, REPO, now=minute(10))
    assert host.since == minute(4)


# ---- Scheduling, the token and GitHub's rate limits -------------------------------------------


class FakeRedis:
    """The few commands the watcher uses, on a clock the test moves. Others run while one waits."""

    def __init__(self) -> None:
        self.now = 0.0
        self.data: dict[str, tuple[int, float]] = {}
        self.queued: list[str] = []

    def _there(self, key: str) -> bool:
        return self.data.get(key, (0, 0.0))[1] > self.now

    async def exists(self, key: str) -> int:
        await asyncio.sleep(0)
        return int(self._there(key))

    async def incr(self, key: str) -> int:
        await asyncio.sleep(0)
        value = self.data[key][0] + 1 if self._there(key) else 1
        self.data[key] = (value, float("inf"))
        return value

    async def expire(self, key: str, seconds: int) -> None:
        await asyncio.sleep(0)
        self.data[key] = (self.data[key][0], self.now + seconds)

    async def set(self, key: str, value: int, *, ex: int, nx: bool = False) -> bool | None:
        await asyncio.sleep(0)
        if nx and self._there(key):
            return None
        self.data[key] = (value, self.now + ex)
        return True

    async def enqueue_job(self, name: str, repo: str, *, _job_id: str, _queue_name: str) -> None:
        assert (name, _job_id, _queue_name) == ("poll_repository", f"watch:{repo}", "arq:queue")
        self.queued.append(repo)


def context(services, repositories: str = "Org/Project,org/other", token: str = "t0ken") -> Any:
    watch = WatchSettings(
        repositories=repositories,
        watch_token=SecretStr(token),
        _env_file=None,  # type: ignore[call-arg]
    )
    return {"watch": watch, "services": services, "redis": FakeRedis()}


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> Callable[[Callable[..., Awaitable[None]]], None]:
    """Replace the poll that ``poll_repository`` starts."""
    return lambda fake: monkeypatch.setattr(watcher, "poll", fake)


async def test_one_job_per_due_repository(services) -> None:
    ctx = context(services, "Org/Project, org/project,org/other")
    await poll(services, Host(), "org/other")
    await schedule_polls(ctx)
    assert ctx["redis"].queued == [REPO]


def test_the_worker_runs_the_watcher_every_minute() -> None:
    assert schedule_polls in [job.coroutine for job in WorkerSettings.cron_jobs]
    (job,) = [f for f in WorkerSettings.functions if getattr(f, "name", "") == "poll_repository"]
    # arq refuses a job id while its result is kept, which would mean one poll an hour.
    assert isinstance(job, Function) and job.keep_result_s == 0


async def test_a_misspelled_repository_does_not_stop_the_others(services) -> None:
    ctx = context(services, "org/project,https://github.com/org/typo")
    with capture_logs() as logs:
        await schedule_polls(ctx)
    assert ctx["redis"].queued == [REPO]
    assert logs[0]["event"] == "watcher.bad_repository"


@pytest.mark.parametrize(
    "repositories, token, logged",
    [("", "", []), ("", "t0ken", []), ("org/project", " ", ["watcher.missing_token"])],
)
async def test_nothing_is_polled_unless_both_settings_are_there(
    services, repositories, token, logged, github
) -> None:
    async def poll(*_: Any) -> None:
        raise AssertionError("polled")

    github(poll)
    ctx = context(services, repositories, token)
    with capture_logs() as logs:
        await schedule_polls(ctx)
        await poll_repository(ctx, REPO)
    assert ctx["redis"].queued == [] and [entry["event"] for entry in logs] == logged


@pytest.mark.parametrize("token", ["t0ken\n", "t0k\nen", "t0ken\x01", "t0kén"])
async def test_a_malformed_token_never_reaches_an_error(services, token, monkeypatch) -> None:
    """httpx quotes a header it refuses, so arq would log the token once a minute."""
    sent: list[str] = []

    async def handle(self: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        sent.append(request.headers["authorization"])
        return httpx.Response(500, request=request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    ctx = context(services, token=token)
    if token.strip() == "t0ken":
        with pytest.raises(httpx.HTTPStatusError) as exc:
            await poll_repository(ctx, REPO)
        assert sent == ["Bearer t0ken"] and "t0k" not in str(exc.value)
    else:
        await poll_repository(ctx, REPO)
        await schedule_polls(ctx)
        assert not sent and not ctx["redis"].queued
    assert "t0k" not in repr(ctx["watch"])


async def test_a_rate_limit_pauses_every_repository_until_it_passes(services, github) -> None:
    calls: list[str] = []

    async def limited(_services: Any, _host: Any, repo: str) -> None:
        calls.append(repo)
        raise RateLimitError(600)

    github(limited)
    ctx = context(services)
    redis = ctx["redis"]
    await poll_repository(ctx, REPO)
    await poll_repository(ctx, "org/other")  # already queued when the limit hit
    await schedule_polls(ctx)
    assert calls == [REPO] and redis.queued == []
    redis.now = 599
    await schedule_polls(ctx)
    assert redis.queued == []
    redis.now = 600
    await schedule_polls(ctx)
    assert redis.queued == ["org/other", REPO]


async def test_repeated_rate_limits_wait_longer_up_to_an_hour(services, github) -> None:
    """GitHub asks for at least a minute, and for growing waits while the limit lasts."""
    asked = iter([0, 0, 300, 0, 0, 0, 0, 999_999])

    async def limited(*_: Any) -> None:
        raise RateLimitError(next(asked))

    github(limited)
    ctx = context(services)
    redis = ctx["redis"]
    waits = []
    for _ in range(8):
        with capture_logs() as logs:
            await poll_repository(ctx, REPO)
        waits.append(logs[0]["seconds"])
        redis.now += waits[-1]
    assert waits == [60, 120, 300, 480, 960, 1920, 3600, 3600]
    redis.now += 3600  # an hour without a limit: start over
    asked = iter([0])
    with capture_logs() as logs:
        await poll_repository(ctx, REPO)
    assert logs[0]["seconds"] == 60


async def test_two_polls_that_hit_one_limit_count_it_once(services, github) -> None:
    both = asyncio.Barrier(2)

    async def limited(*_: Any) -> None:
        await both.wait()
        raise RateLimitError(0)

    github(limited)
    ctx = context(services)
    with capture_logs() as logs:
        await asyncio.gather(poll_repository(ctx, REPO), poll_repository(ctx, "org/other"))
    assert [entry["seconds"] for entry in logs] == [60]


async def test_a_missing_permission_pauses_nobody(services, monkeypatch) -> None:
    async def forbidden(self: Any, request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, request=request, json={"message": "Resource not accessible"})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbidden)
    ctx = context(services)
    with pytest.raises(httpx.HTTPStatusError):
        await poll_repository(ctx, REPO)
    await schedule_polls(ctx)
    assert ctx["redis"].queued == ["org/other", REPO]


def test_only_the_workers_get_the_watcher_token(settings) -> None:
    compose = (Path(__file__).resolve().parents[1] / "docker-compose.yml").read_text()
    workers = compose.split("\n  relay-workers:\n", 1)[1].split("\n  relay-", 1)[0]
    assert "RELAY_GITHUB_WATCH_TOKEN: ${RELAY_GITHUB_WATCH_TOKEN:-}\n" in workers
    assert "WATCH_TOKEN" not in compose.replace(workers, "") and "env_file" not in compose
    assert "watch_token" not in type(settings).model_fields  # what relay-api reads
