"""`relay meeting retry`: a person puts a failed or stuck meeting back in the queue (issue #22)."""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from typing import Any

import httpx
import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import event, select, update
from sqlalchemy.engine import make_url
from typer.testing import CliRunner

from relayagents.cli import main
from relayagents.cli.client import Credentials, RelayClient
from relayagents.core.models import ActionItemRow, DecisionRow, MeetingRow
from relayagents.core.queue import INGEST_QUEUE, WORKER_QUEUE
from relayagents.core.store import EventStore
from relayagents.ingest.fixture import FixtureTranscriber
from relayagents.ingest.worker import transcribe_meeting
from relayagents.tools.context import Services
from relayagents.workers import pm
from relayagents.workers.jobs import extract_meeting, requeue_stale_meetings

from .conftest import FIXTURES, auth
from .test_meeting_recovery import ArqLikeQueue, _add_meeting

SAMPLE = FIXTURES / "transcript_sample.json"


@pytest.fixture
def queue(app) -> ArqLikeQueue:  # type: ignore[no-untyped-def]
    app.state.redis = ArqLikeQueue()
    return app.state.redis


async def _retry(
    client: httpx.AsyncClient, token: str, meeting_id: str = "mtg_1", *, force: bool = False
) -> httpx.Response:
    return await client.post(
        f"/v1/meetings/{meeting_id}/retry", json={"force": force}, headers=auth(token)
    )


async def _meeting(services: Services, meeting_id: str = "mtg_1") -> MeetingRow:
    async with services.db.session() as session:
        row = await session.get(MeetingRow, meeting_id)
    assert row is not None
    return row


# ---- by status -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("files", "job", "on"),
    [
        ({"audio_path": "/a.wav"}, "transcribe_meeting", INGEST_QUEUE),
        (
            {"audio_path": "/a.wav", "transcript_path": "/t.json"},
            "extract_meeting",
            WORKER_QUEUE,
        ),
    ],
)
async def test_a_failed_meeting_is_queued_for_the_step_it_still_needs(
    client: httpx.AsyncClient,
    team,  # type: ignore[no-untyped-def]
    services: Services,
    queue: ArqLikeQueue,
    files: dict[str, str],
    job: str,
    on: str,
) -> None:
    await _add_meeting(services, "mtg_1", "failed", **files)
    await _add_meeting(services, "mtg_2", "failed", **files)
    async with services.db.session() as session:
        await session.execute(update(MeetingRow).values(error="RuntimeError: no token"))
        await session.commit()
    queue.finish(f"{job}:mtg_1")  # arq still keeps the failed job's result under the same id

    r = await _retry(client, team["ada"]["human"])

    assert r.status_code == 200, r.text
    assert r.json()["status"] == "queued" and r.json()["error"] is None
    assert r.json()["enqueued"] is True
    assert queue.jobs == [(job, ("mtg_1",), f"{job}:mtg_1", on)]
    row = await _meeting(services)
    assert row.status == "queued" and row.error is None
    other = await _meeting(services, "mtg_2")
    assert other.status == "failed" and other.error == "RuntimeError: no token"


@pytest.mark.parametrize(
    ("status", "job"),
    [("transcribing", "transcribe_meeting"), ("extracting", "extract_meeting")],
)
async def test_a_meeting_that_may_still_be_running_needs_force(
    client: httpx.AsyncClient,
    team,  # type: ignore[no-untyped-def]
    services: Services,
    queue: ArqLikeQueue,
    status: str,
    job: str,
) -> None:
    transcript = "/t.json" if status == "extracting" else None
    await _add_meeting(services, "mtg_1", status, audio_path="/a.wav", transcript_path=transcript)

    refused = await _retry(client, team["ada"]["human"])

    assert refused.status_code == 409 and "may still be active" in refused.json()["detail"]
    assert (await _meeting(services)).status == status and queue.jobs == []

    forced = await _retry(client, team["ada"]["human"], force=True)

    assert forced.status_code == 200 and forced.json()["enqueued"] is True
    assert (await _meeting(services)).status == "queued"
    assert [j[0] for j in queue.jobs] == [job]


async def test_a_queued_meeting_only_gets_a_job_it_is_missing(
    client: httpx.AsyncClient,
    team,  # type: ignore[no-untyped-def]
    services: Services,
    queue: ArqLikeQueue,
) -> None:
    await _add_meeting(services, "mtg_1", "queued", transcript_path="/t.json")

    lost = await _retry(client, team["ada"]["human"])
    again = await _retry(client, team["ada"]["human"])

    assert (lost.status_code, lost.json()["enqueued"]) == (200, True)
    assert (again.status_code, again.json()["enqueued"]) == (200, False)
    assert "already holds a job" in again.json()["message"]
    assert len(queue.jobs) == 1 and (await _meeting(services)).status == "queued"


@pytest.mark.parametrize("force", [False, True])
async def test_a_done_meeting_is_never_retried(
    client: httpx.AsyncClient,
    team,  # type: ignore[no-untyped-def]
    services: Services,
    queue: ArqLikeQueue,
    force: bool,
) -> None:
    await _add_meeting(services, "mtg_1", "done", transcript_path="/t.json")

    r = await _retry(client, team["ada"]["human"], force=force)

    assert r.status_code == 409 and "done" in r.json()["detail"]
    assert (await _meeting(services)).status == "done" and queue.jobs == []


# ---- who may -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("who", "kind", "expected"),
    [
        ("grace", "human", 200),  # uploaded it
        ("ada", "human", 200),  # admin
        ("linus", "human", 403),
        ("grace", "agent", 403),
        ("ada", "agent", 403),
    ],
)
async def test_only_the_uploader_or_an_admin_may_retry(
    client: httpx.AsyncClient,
    team,  # type: ignore[no-untyped-def]
    services: Services,
    queue: ArqLikeQueue,
    who: str,
    kind: str,
    expected: int,
) -> None:
    await _add_meeting(services, "mtg_1", "failed", transcript_path="/t.json")
    async with services.db.session() as session:
        row = await session.get(MeetingRow, "mtg_1")
        assert row is not None
        row.created_by = "grace"
        await session.commit()

    r = await _retry(client, team[who][kind])

    assert r.status_code == expected, r.text
    assert (await _meeting(services)).status == ("queued" if expected == 200 else "failed")
    assert len(queue.jobs) == (1 if expected == 200 else 0)


async def test_an_unknown_meeting_is_the_same_404_as_status(
    client: httpx.AsyncClient,
    team,  # type: ignore[no-untyped-def]
    queue: ArqLikeQueue,
) -> None:
    status = await client.get("/v1/meetings/mtg_none", headers=auth(team["linus"]["human"]))
    r = await _retry(client, team["linus"]["human"], "mtg_none")
    assert r.status_code == status.status_code == 404 and r.json() == status.json()


# ---- when the job cannot be queued yet -----------------------------------------------------------


async def test_a_retry_says_so_when_the_old_job_is_still_in_the_queue(
    client: httpx.AsyncClient,
    team,  # type: ignore[no-untyped-def]
    services: Services,
    queue: ArqLikeQueue,
) -> None:
    """A job marks its meeting ``failed`` a moment before arq removes the job, and an enqueue in
    between is a no-op. The next sweep has to pick the meeting up."""
    await _add_meeting(services, "mtg_1", "failed", transcript_path="/t.json")
    queue.held.add("extract_meeting:mtg_1")

    r = await _retry(client, team["ada"]["human"])

    assert r.status_code == 200 and r.json()["enqueued"] is False
    assert "already holds a job" in r.json()["message"] and "sweep" in r.json()["message"]
    queue.finish("extract_meeting:mtg_1")
    swept = await requeue_stale_meetings({"services": services, "redis": queue})
    assert swept["requeued"] == ["mtg_1"]


class _DownQueue:
    def __init__(self, error: Exception) -> None:
        self.error = error

    async def delete(self, *keys: str) -> None:
        raise self.error


@pytest.mark.parametrize(
    "redis", [None, _DownQueue(RedisConnectionError("refused")), _DownQueue(OSError("no route"))]
)
async def test_a_retry_without_redis_says_the_job_is_not_queued_yet(
    client: httpx.AsyncClient,
    app,  # type: ignore[no-untyped-def]
    team,  # type: ignore[no-untyped-def]
    services: Services,
    redis: Any,
) -> None:
    app.state.redis = redis
    await _add_meeting(services, "mtg_1", "failed", transcript_path="/t.json")

    r = await _retry(client, team["ada"]["human"])

    assert r.status_code == 200 and r.json()["enqueued"] is False
    assert "Redis" in r.json()["message"] and "sweep" in r.json()["message"]
    assert (await _meeting(services)).status == "queued"


# ---- compare-and-set -----------------------------------------------------------------------------


@pytest.mark.parametrize("became", ["done", "queued"])  # the worker finished; another retry won
async def test_a_retry_that_lost_the_meeting_changes_nothing(
    client: httpx.AsyncClient,
    team,  # type: ignore[no-untyped-def]
    services: Services,
    queue: ArqLikeQueue,
    became: str,
) -> None:
    await _add_meeting(services, "mtg_1", "extracting", transcript_path="/t.json")
    path = make_url(services.settings.database_url).database

    def moves_on(*_: Any) -> None:  # right after the retry read the row, before it writes
        with sqlite3.connect(str(path)) as other:
            other.execute("UPDATE meetings SET status = ? WHERE id = 'mtg_1'", (became,))

    event.listen(MeetingRow, "load", moves_on)
    try:
        r = await _retry(client, team["ada"]["human"], force=True)
    finally:
        event.remove(MeetingRow, "load", moves_on)

    assert r.status_code == 409 and f"is {became} now" in r.json()["detail"]
    assert (await _meeting(services)).status == became and queue.jobs == []


# ---- end to end ----------------------------------------------------------------------------------


class _NeedsToken:
    async def transcribe(self, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("diarization needs a Hugging Face token")


async def test_a_meeting_that_failed_twice_ends_with_its_outcomes_recorded_once(
    client: httpx.AsyncClient,
    team,  # type: ignore[no-untyped-def]
    services: Services,
    queue: ArqLikeQueue,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Transcription fails, then extraction fails after the summary reached Slack, then it works."""
    token = team["grace"]["human"]
    jobs: dict[str, Any] = {
        "transcribe_meeting": transcribe_meeting,
        "extract_meeting": extract_meeting,
    }

    async def work(transcriber: Any = None) -> None:
        """What the workers do: run each job, which may queue the next, until the queue is empty."""
        ctx = {"services": services, "db": services.db, "redis": queue, "transcriber": transcriber}
        while queue.jobs:
            function, args, job_id, _ = queue.jobs.pop(0)
            assert job_id is not None
            try:
                await jobs[function](ctx, *args)
            finally:
                queue.finish(job_id)

    r = await client.post(
        "/v1/meetings",
        data={"participants": "ada,grace,linus"},
        files={"audio": ("m.wav", b"RIFF0000WAVE", "audio/wav")},
        headers=auth(token),
    )
    meeting_id = r.json()["id"]

    with pytest.raises(RuntimeError, match="Hugging Face"):
        await work(_NeedsToken())
    assert (await _meeting(services, meeting_id)).status == "failed"
    assert (await _retry(client, token, meeting_id)).json()["enqueued"] is True

    async def database_gone(*args: Any) -> None:
        raise RuntimeError("database went away")

    with monkeypatch.context() as broken, pytest.raises(RuntimeError, match="database went away"):
        broken.setattr(pm.broker, "agent_for_user", database_gone)
        await work(FixtureTranscriber(SAMPLE))
    assert (await _meeting(services, meeting_id)).status == "failed"
    async with services.db.session() as session:  # the failed extraction left nothing in the log
        left = await EventStore(session).query(thread_id=meeting_id)
    assert [e.type for e in left] == ["meeting.started"]
    assert (await _retry(client, token, meeting_id)).json()["enqueued"] is True

    await work()

    row = await _meeting(services, meeting_id)
    assert row.status == "done" and row.error is None
    async with services.db.session() as session:
        events = await EventStore(session).query(thread_id=meeting_id, limit=1000)
        decisions = (await session.scalars(select(DecisionRow))).all()
        items = (await session.scalars(select(ActionItemRow))).all()
    count = Counter(e.type for e in events)
    assert count["transcript.segment"] == len(json.loads(SAMPLE.read_text())["segments"])
    assert count["decision.made"] == len(decisions) == len({d.statement for d in decisions}) > 0
    assert count["action_item.created"] == len(items) == len({i.title for i in items}) > 0
    assert len(services.chat.posts) == 2  # type: ignore[union-attr]  # Slack cannot be rolled back


# ---- CLI -----------------------------------------------------------------------------------------


@pytest.mark.parametrize(("flags", "force"), [([], False), (["--force"], True)])
def test_the_cli_asks_the_node(
    monkeypatch: pytest.MonkeyPatch, flags: list[str], force: bool
) -> None:
    seen: list[httpx.Request] = []

    def node(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"message": "queued again"})

    relay = RelayClient(Credentials("https://node", "rly_x"), transport=httpx.MockTransport(node))
    monkeypatch.setattr(main, "_client", lambda: relay)

    result = CliRunner().invoke(main.app, ["meeting", "retry", "mtg_1", *flags])

    assert result.exit_code == 0 and "queued again" in result.output
    assert [(r.method, r.url.path) for r in seen] == [("POST", "/v1/meetings/mtg_1/retry")]
    assert json.loads(seen[0].content) == {"force": force}
