"""Worker, event log, replay, Slack, and the generated reviewer endpoint together."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr
from sqlalchemy import update

from relayagents.core.events import Actor
from relayagents.core.models import PullCursorRow, UserRow
from relayagents.core.projections import open_pulls, rebuild
from relayagents.core.protocols import PullRequest, RepositoryChanges
from relayagents.core.store import EventStore
from relayagents.tools.rest import TOOLS_PREFIX
from relayagents.workers.digest import build_digest
from relayagents.workers.standup import gather
from relayagents.workers.watcher import WatchSettings, poll, schedule_polls
from tests.conftest import auth

START = datetime.now(UTC) - timedelta(minutes=1)
REPO = "org/project"


def minute(offset):
    return START + timedelta(minutes=offset)


def pull(number, author, *paths, created=1, **kwargs):
    return PullRequest(
        number=number,
        author=author,
        title="Fix <!channel>",
        draft=False,
        paths=list(paths),
        created_at=minute(created),
        updated_at=minute(created),
    ).model_copy(update=kwargs)


class Host:
    def __init__(self, *pulls, policy=None):
        self.batch = RepositoryChanges(pulls=list(pulls), policy=policy)
        self.since = None

    async def changes(self, repo, since):
        self.since = since
        return self.batch


@pytest.fixture
async def members(services, team):
    async with services.db.session() as session:
        for name in team:
            await session.execute(
                update(UserRow).where(UserRow.id == name).values(github_login=name + "-gh")
            )
        await session.commit()
    return team


async def events(services):
    async with services.db.session() as session:
        return [e for e in await EventStore(session).query() if e.source == "github"]


async def test_baseline_draft_overlap_replay_and_merge(services, members):
    first = pull(1, "Ada-GH", "src/x", "uv.lock", created=-500)
    await poll(services, Host(first), REPO, now=START)
    assert not await events(services)
    second = pull(2, "grace-gh", "uv.lock", "src/x", draft=True)
    host = Host(second, policy='[overlap]\nignore=["*.lock"]')
    await poll(services, host, REPO.upper(), now=minute(5))
    assert host.since == minute(-1)
    opened, overlap = await events(services)
    assert opened.actor == Actor.human("grace")
    assert overlap.type == "overlap.detected" and overlap.payload.paths == ["src/x"]
    assert [m["user_id"] for m in services.chat.dms] == ["ada", "grace"]
    assert "/pull/2" in services.chat.dms[0]["text"]
    assert all("uv.lock" not in m["text"] for m in services.chat.dms)
    async with services.db.session() as session:
        assert not (await gather(session, "grace", now=minute(6))).doing
        await rebuild(session, EventStore(session))
        await session.commit()
    await poll(services, host, REPO, now=minute(10))
    assert host.since == minute(4)
    await poll(services, Host(pull(2, "grace-gh", "src/other")), REPO, now=minute(15))
    await poll(services, Host(pull(2, "grace-gh", "src/x")), REPO, now=minute(20))
    assert len(services.chat.dms) == 2
    async with services.db.session() as session:
        draft = await gather(session, "grace", now=minute(21))
        assert len(draft.doing) == 1 and "&lt;!channel&gt;" in draft.doing[0]
    merged = pull(
        2, "grace-gh", "src/x", merged_at=minute(24), closed_at=minute(24), closed_by="ada-gh"
    )
    closed = first.model_copy(update={"closed_at": minute(22)})
    await poll(services, Host(merged, closed), REPO, now=minute(25))
    await poll(services, Host(merged, closed), REPO, now=minute(26))
    observed = await events(services)
    assert [e.type for e in observed] == [
        "pr.updated",
        "overlap.detected",
        "pr.opened",
        "pr.updated",
        "pr.merged",
        "pr.closed",
    ]
    assert observed[-2].payload.closed_by == "ada-gh"
    async with services.db.session() as session:
        await rebuild(session, EventStore(session))
        assert not await open_pulls(session, REPO)
        draft = await gather(session, "grace", now=minute(27))
        assert not draft.doing and len(draft.done) == 1
        assert draft.cited_event_ids == [observed[-2].id]
    digest = build_digest(observed, window_start=START, window_end=minute(27))
    assert digest.shipped == ["org/project#2 Fix &lt;!channel&gt; (grace)"]


async def test_no_backfill_or_notifications_for_existing_pairs(services, members):
    first = pull(1, "ada-gh", "src/x", created=-500)
    second = pull(2, "grace-gh", "src/x", created=-100)
    await poll(services, Host(first, second), REPO, now=START)
    await poll(
        services,
        Host(first, second, pull(3, "user", "x", created=-500, closed_at=minute(-10))),
        REPO,
        now=minute(5),
    )
    assert not await events(services)
    await poll(
        services, Host(pull(1, "ada-gh", "src/x", "new", created=-500)), REPO, now=minute(10)
    )
    assert [e.type for e in await events(services)] == ["pr.updated"]
    assert not services.chat.dms


@pytest.mark.parametrize("policy", ['[overlap]\nmode="off"', '[overlap]\nignore=["src/"]'])
async def test_policy_prevents_pair(services, members, policy):
    await poll(services, Host(), REPO, now=START)
    await poll(
        services,
        Host(pull(1, "ada-gh", "src/x"), pull(2, "grace-gh", "src/x"), policy=policy),
        REPO,
        now=minute(5),
    )
    assert [e.type for e in await events(services)] == ["pr.opened", "pr.opened"]
    assert not services.chat.dms


async def test_invalid_policy_keeps_watermark(services):
    await poll(services, Host(), REPO, now=START)
    with pytest.raises(ValueError):
        await poll(services, Host(policy='[overlap]\nmode="of"'), REPO, now=minute(5))
    async with services.db.session() as session:
        assert (await session.get(PullCursorRow, REPO)).checked_at == START


async def test_unmapped_same_author_and_short_lived(services, members):
    await poll(services, Host(), REPO, now=START)
    await poll(
        services,
        Host(
            pull(1, "external", "x"),
            pull(2, "EXTERNAL", "x"),
            pull(3, "ada-gh", "x", closed_at=minute(3), merged_at=minute(3)),
        ),
        REPO,
        now=minute(5),
    )
    observed = await events(services)
    assert [e.type for e in observed] == ["pr.opened"] * 3 + ["pr.merged"]
    assert observed[0].actor == Actor.system("relay.github")
    assert not services.chat.dms
    async with services.db.session() as session:
        draft = await gather(session, "ada", now=minute(6))
        assert not draft.doing and len(draft.done) == 1


async def test_failed_dm_does_not_duplicate_or_block_other_recipient(services, members):
    await poll(services, Host(), REPO, now=START)
    host = Host(pull(1, "ada-gh", "<!channel>"), pull(2, "grace-gh", "<!channel>"))
    services.chat.dm = AsyncMock(side_effect=[TimeoutError(), None])
    await poll(services, host, REPO, now=minute(5))
    await poll(services, host, REPO, now=minute(10))
    assert services.chat.dm.await_count == 2
    assert "&lt;!channel&gt;" in services.chat.dm.await_args.args[1]


async def test_rank_open_pr_authors_via_rest(services, members, client):
    await poll(
        services,
        Host(
            pull(1, "grace-gh", "x"),
            pull(2, "GRACE-gh", "x"),
            pull(3, "linus-gh", "y"),
            pull(4, "outside", "x"),
            pull(5, "ada-gh", "y"),
        ),
        REPO,
        now=START,
    )

    async def suggest(**extra):
        response = await client.post(
            f"{TOOLS_PREFIX}/suggest",
            headers=auth(members["ada"]["agent"]),
            json={"repo": REPO.upper(), "paths": ["x", "y"], "pr": 3, **extra},
        )
        assert response.status_code == 200, response.text
        return response.json()

    result = await suggest()
    assert result["unmapped"] == ["@outside"]
    assert result["candidates"] == [
        {
            "user": "grace",
            "github_login": "grace-gh",
            "score": 0.5,
            "reasons": ["open pull requests touch 1 of 2 changed files"],
        }
    ]
    assert not (await suggest(repo="org/other"))["candidates"]
    assert not (await suggest(policy='[review]\nignore=["x"]'))["candidates"]
    services.settings.suggest_weight_overlap = 0
    assert not (await suggest())["candidates"]


async def test_schedule_one_job_per_due_repository(services):
    settings = WatchSettings(
        repositories="Org/Project,org/project", watch_token=SecretStr("test"), _env_file=None
    )
    ctx = {"watch": settings, "services": services, "redis": AsyncMock()}
    await schedule_polls(ctx)
    ctx["redis"].enqueue_job.assert_awaited_once_with(
        "poll_repository", REPO, _job_id=f"watch:{REPO}", _queue_name="arq:queue"
    )
    await poll(services, Host(), REPO)
    await schedule_polls(ctx)
    assert ctx["redis"].enqueue_job.await_count == 1


@pytest.mark.parametrize("policy, count", [(None, 2), ('[overlap]\nmode="off"', 0)])
async def test_recover_unattempted_delivery_with_current_policy(
    services, members, monkeypatch, policy, count
):
    await poll(services, Host(), REPO, now=START)
    with monkeypatch.context() as patch:
        patch.setattr(
            "relayagents.workers.watcher.deliver_pending",
            AsyncMock(side_effect=RuntimeError("worker interrupted")),
        )
        with pytest.raises(RuntimeError, match="interrupted"):
            await poll(
                services,
                Host(pull(1, "ada-gh", "x"), pull(2, "grace-gh", "x")),
                REPO,
                now=minute(1),
            )
    assert not services.chat.dms
    await poll(services, Host(policy=policy), REPO, now=minute(2))
    await poll(services, Host(), REPO, now=minute(3))
    assert len(services.chat.dms) == count
    assert len(await events(services)) == 3


async def test_concurrent_polls_share_one_commit(services, members):
    import asyncio

    await poll(services, Host(), REPO, now=START)
    barrier = asyncio.Barrier(3)

    class ConcurrentHost(Host):
        async def changes(self, repo, since):
            await barrier.wait()
            return self.batch

    host = ConcurrentHost(pull(1, "ada-gh", "x"), pull(2, "grace-gh", "x"))
    await asyncio.gather(*(poll(services, host, REPO, now=minute(5)) for _ in range(3)))
    assert len(await events(services)) == 3
    assert len(services.chat.dms) == 2


async def test_poll_rolls_back_cursor_and_observations_together(services, members, monkeypatch):
    await poll(services, Host(), REPO, now=START)

    def fail(*args):
        raise TimeoutError

    host = Host(pull(1, "ada-gh", "x"), pull(2, "grace-gh", "x"))
    with monkeypatch.context() as patch:
        patch.setattr("relayagents.workers.watcher.new_overlaps", fail)
        with pytest.raises(TimeoutError):
            await poll(services, host, REPO, now=minute(5))
    assert not await events(services)
    await poll(services, host, REPO, now=minute(10))
    assert host.since == minute(-1)
    assert len(await events(services)) == 3


async def test_deactivated_watcher_stops_influencing_ranking(services):
    await poll(services, Host(pull(1, "ada-gh", "x")), REPO, now=START)
    async with services.db.session() as session:
        assert await open_pulls(session, REPO, fresh_at=minute(14))
        assert not await open_pulls(session, REPO, fresh_at=minute(16))
        assert await open_pulls(session, REPO)


async def test_simultaneous_startup_is_silent(services, members):
    import asyncio

    barrier = asyncio.Barrier(2)

    class ConcurrentHost(Host):
        async def changes(self, repo, since):
            await barrier.wait()
            return self.batch

    host = ConcurrentHost(pull(1, "ada-gh", "x"), pull(2, "grace-gh", "x"))
    await asyncio.gather(*(poll(services, host, REPO, now=minute(5)) for _ in range(2)))
    assert not await events(services)
    assert not services.chat.dms


async def test_reopen_and_convert_back_to_draft(services, members):
    await poll(services, Host(), REPO, now=START)
    pr = pull(1, "ada-gh", "main.py")
    for n, changes in enumerate([{}, {"closed_at": minute(2)}, {}, {"draft": True}], 1):
        await poll(services, Host(pr.model_copy(update=changes)), REPO, now=minute(n))
        async with services.db.session() as session:
            draft = await gather(session, "ada", now=minute(n))
            assert len(draft.doing) == int(n in (1, 3))
    assert [e.type for e in await events(services)] == [
        "pr.opened",
        "pr.closed",
        "pr.opened",
        "pr.updated",
    ]


async def test_ambiguous_login_cannot_receive_overlap(services, members):
    async with services.db.session() as session:
        await session.execute(
            update(UserRow).where(UserRow.id == "linus").values(github_login="ADA-gh")
        )
        await session.commit()
    await poll(services, Host(), REPO, now=START)
    await poll(
        services, Host(pull(1, "ada-gh", "x"), pull(2, "grace-gh", "x")), REPO, now=minute(5)
    )
    assert [m["user_id"] for m in services.chat.dms] == ["grace"]
    assert (await events(services))[0].actor == Actor.system("relay.github")
