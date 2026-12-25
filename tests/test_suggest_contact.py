"""Who to ask (ADR-0015): evidence from the event log, ranking, and `suggest(kind="contact")`."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import typer
from pydantic import ValidationError
from sqlalchemy.event import listen
from typer.testing import CliRunner

from relayagents.connectors.slack.chat import RecordingChatApp
from relayagents.core import suggestions
from relayagents.core.events import (
    ActionItemClosed,
    ActionItemCreated,
    ActionItemUpdated,
    Actor,
    AgentMessage,
    DecisionMade,
    Event,
    Payload,
    QuestionAnswered,
    QuestionOpened,
    ReportPosted,
    Source,
    StandupPosted,
    SuggestionMade,
    TranscriptSegment,
)
from relayagents.core.models import UserRow
from relayagents.core.projections import apply, rebuild
from relayagents.core.store import EventStore
from relayagents.core.suggestions import Evidence, Scored, score_contacts, topic_evidence
from relayagents.tools.cli import register_tool_commands
from relayagents.tools.context import Services
from relayagents.tools.rest import TOOLS_PREFIX
from relayagents.tools.schemas import SuggestInput
from tests.conftest import auth

GRACE, LINUS = Actor.human("grace"), Actor.human("linus")
GRACES_AGENT = Actor.agent("grace.claude-code")
Team = dict[str, dict[str, str]]


async def _log(
    services: Services, payload: Payload, by: Actor, *, days: float = 0, source: Source = "api"
) -> Event:
    """Append and project one event that happened ``days`` ago."""
    event = Event.new(payload, actor=by, source=source, ts=datetime.now(UTC) - timedelta(days=days))
    async with services.db.session() as session:
        await EventStore(session).append(event)
        await apply(session, event)
        await session.commit()
    return event


async def _in_thread(
    services: Services, thread: str, payload: Payload, agent: str, *, source: Any = "a2a"
) -> None:
    event = Event.new(payload, actor=Actor.agent(agent), source=source, thread_id=thread)
    async with services.db.session() as session:
        await EventStore(session).append(event)
        await session.commit()


async def _message(services: Services, by: str, to: str, thread: str, **fields: Any) -> None:
    await _in_thread(services, thread, AgentMessage(from_agent=by, to_agent=to, **fields), by)


async def _rank(
    services: Services, *topics: str, repository: tuple[Scored, ...] = ()
) -> list[Scored]:
    """What ada gets when she asks about these topics."""
    async with services.db.session() as session:
        evidence = await topic_evidence(session, topics)
    return score_contacts(
        repository, evidence, topics=len(topics), requester="ada", now=datetime.now(UTC)
    )


def _scores(ranked: list[Scored]) -> list[tuple[str, float]]:
    return [(s.user, s.score) for s in ranked]


# ---- what counts as evidence, and whose it is -----------------------------------------------


@pytest.mark.parametrize(
    ("payload", "by", "says"),
    [
        (ReportPosted(text="Moved ingest to its own queue"), GRACE, "reported"),
        (ReportPosted(text="Moved ingest to its own queue"), GRACES_AGENT, "reported"),
        (QuestionAnswered(question_id="q", answer="The ingest queue is arq"), GRACE, "answered"),
        (
            QuestionAnswered(question_id="q", answer="The ingest queue is arq"),
            GRACES_AGENT,
            "answered",
        ),
        (
            DecisionMade(decision_id="d", statement="One queue for ingest", decided_by=["grace"]),
            Actor.agent("grace.claude-code"),
            "decided",
        ),
        (
            ActionItemCreated(item_id="i", title="Split the ingest queue", assignee="grace"),
            LINUS,
            "is assigned",
        ),
    ],
)
async def test_an_event_points_to_the_person_who_knows(
    services: Services, team: Team, payload: Payload, by: Actor, says: str
) -> None:
    event = await _log(services, payload, by)
    (grace,) = await _rank(services, "ingest queue")
    assert (grace.user, grace.score, grace.event_ids) == ("grace", 1.0, (event.id,))
    (reason,) = grace.reasons
    assert reason.startswith(f'{says} "')
    assert reason.endswith(f'" ({event.ts:%Y-%m-%d}, {event.id})')


@pytest.mark.parametrize(
    ("change", "says"),
    [
        (ActionItemUpdated(item_id="i", note="ingest queue is live"), "is assigned"),
        (ActionItemClosed(item_id="i", note="ingest queue is live"), "was assigned"),
    ],
)
async def test_a_note_on_an_item_counts_and_the_reason_names_the_item(
    services: Services, team: Team, change: Payload, says: str
) -> None:
    await _log(
        services, ActionItemCreated(item_id="i", title="Fix uploads", assignee="grace"), LINUS
    )
    event = await _log(services, change, LINUS)
    (grace,) = await _rank(services, "ingest queue")
    assert grace.user == "grace"
    assert grace.reasons == (f'{says} "Fix uploads" ({event.ts:%Y-%m-%d}, {event.id})',)


async def test_an_item_points_to_its_current_assignee(services: Services, team: Team) -> None:
    item = ActionItemCreated(item_id="i", title="Ingest queue", assignee="grace")
    created = await _log(services, item, GRACE, days=3)
    handed_on = await _log(services, ActionItemUpdated(item_id="i", assignee="linus"), GRACE)
    (linus,) = await _rank(services, "ingest queue")
    # Both are cited: one names the topic, and the other says whose the item is now.
    assert (linus.user, linus.event_ids) == ("linus", (created.id, handed_on.id))
    assert linus.reasons == (
        f'is assigned "Ingest queue" ({handed_on.ts:%Y-%m-%d}, {created.id}, {handed_on.id})',
    )


async def test_a_second_item_under_the_same_id_is_nobodys(services: Services, team: Team) -> None:
    item = ActionItemCreated(item_id="i", title="Fix uploads", assignee="grace")
    await _log(services, item, GRACE)
    copy = ActionItemCreated(item_id="i", title="Run the payments system", assignee="grace")
    await _log(services, copy, LINUS)
    assert await _rank(services, "payments") == []
    assert _scores(await _rank(services, "uploads")) == [("grace", 1.0)]


@pytest.mark.parametrize(
    ("payload", "source"),
    [
        (
            QuestionOpened(question_id="q", text="How is the ingest queue run?", asked_of="grace"),
            "api",
        ),
        (
            TranscriptSegment(
                meeting_id="m",
                segment_id="s",
                speaker="grace",
                start_s=0,
                end_s=1,
                text="ingest queue",
            ),
            "meeting",
        ),
        (StandupPosted(user_id="grace", mode="auto", done=["ingest queue"]), "api"),
        # Older rows name speakers that diarization guessed; a meeting's decision is the team's.
        (DecisionMade(decision_id="d", statement="Ingest queue", decided_by=["grace"]), "meeting"),
        (DecisionMade(decision_id="d", statement="Ingest queue"), "api"),
        (DecisionMade(decision_id="d", statement="Ingest queue", decided_by=["SPEAKER_00"]), "api"),
        (ActionItemCreated(item_id="i", title="Ingest queue", assignee="mallory"), "api"),
        (ActionItemCreated(item_id="i", title="Ingest queue"), "api"),
        (ActionItemUpdated(item_id="no-such-item", note="ingest queue"), "api"),
    ],
)
async def test_these_events_point_to_nobody(
    services: Services, team: Team, payload: Payload, source: Source
) -> None:
    await _log(services, payload, Actor.system("relay.extractor"), source=source)
    assert await _rank(services, "ingest queue") == []


async def test_a_decision_is_found_by_its_topic(services: Services, team: Team) -> None:
    await _log(
        services,
        DecisionMade(
            decision_id="d", statement="Use pgvector", topic="storage", decided_by=["grace"]
        ),
        GRACE,
    )
    assert _scores(await _rank(services, "storage")) == [("grace", 1.0)]


async def test_an_answer_is_found_by_its_question(services: Services, team: Team) -> None:
    question = QuestionOpened(question_id="q", text="How is the ingest queue run?")
    asked = await _log(services, question, Actor.human("ada"), days=100)
    await _log(services, QuestionOpened(question_id="q2", text="Who has the badge?"), LINUS)
    assert await _rank(services, "ingest queue") == []
    reply = await _log(services, QuestionAnswered(question_id="q", answer="arq"), GRACES_AGENT)
    await _log(services, QuestionAnswered(question_id="q2", answer="Me"), LINUS)
    (grace,) = await _rank(services, "ingest queue")
    assert (grace.user, grace.score, grace.event_ids) == ("grace", 1.0, (asked.id, reply.id))
    # Both are shown, because the answer may be "no idea".
    assert grace.reasons == (
        f'answered "How is the ingest queue run?" with "arq"'
        f" ({reply.ts:%Y-%m-%d}, {asked.id}, {reply.id})",
    )
    both = await _rank(services, "ingest queue", "badge")
    assert sorted(_scores(both)) == [("grace", 0.5), ("linus", 0.5)]


async def test_a_copied_question_does_not_change_what_someone_answered(
    services: Services, team: Team
) -> None:
    question = QuestionOpened(question_id="q", text="Is the cache live?")
    await _log(services, question, Actor.human("ada"))
    await _log(services, QuestionAnswered(question_id="q", answer="Yes"), GRACE)
    copy = QuestionOpened(question_id="q", text="Do you run the payments system?")
    await _log(services, copy, LINUS)
    assert await _rank(services, "payments") == []
    assert _scores(await _rank(services, "cache")) == [("grace", 1.0)]


async def test_an_agents_reply_to_ask_is_an_answer(client: httpx.AsyncClient, team: Team) -> None:
    # Review of #75: `ask` records the reply as a message, not as question.answered, so the usual
    # way to answer a question pointed to nobody.
    async def ask(question: str, thread: str | None = None) -> dict[str, Any]:
        body = {"user": "grace", "question": question, "thread_id": thread}
        return await _tool(client, team["ada"]["agent"], "ask", **body)

    async def reply(task: str, state: str, text: str) -> None:
        r = await client.post(
            f"/a2a/tasks/{task}",
            json={"state": state, "message": {"role": "agent", "parts": [{"text": text}]}},
            headers=auth(team["grace"]["agent"]),
        )
        assert r.status_code == 200, r.text

    async def suggested() -> list[dict[str, Any]]:
        body = {"kind": "contact", "topics": ["ingest queue"]}
        out = await _tool(client, team["linus"]["agent"], "suggest", **body)
        return out["candidates"]

    asked = await ask("How is the ingest queue run?")
    other = await ask("Who has the badge?", asked["thread_id"])
    await reply(asked["task_id"], "working", "Looking")
    await reply(asked["task_id"], "input_required", "Which one?")
    await reply(other["task_id"], "completed", "I do")
    assert await suggested() == []
    await reply(asked["task_id"], "completed", "With arq")
    (grace,) = await suggested()
    assert (grace["user"], grace["score"]) == ("grace", 1.0)
    said = 'answered "How is the ingest queue run?" with "With arq" ('
    assert len(grace["reasons"]) == 1 and grace["reasons"][0].startswith(said)
    (made,) = [
        e
        for e in await _events(client, team["ada"]["human"], "suggestion.made")
        if e["payload"]["candidates"]
    ]
    cited = made["payload"]["candidates"][0]["event_ids"]
    messages = await _events(client, team["ada"]["human"], "agent.message")
    questions = await _events(client, team["ada"]["human"], "question.opened")
    assert cited == [
        *(e["id"] for e in questions if "ingest" in e["payload"]["text"]),
        *(e["id"] for e in messages if e["payload"]["text"] == "With arq"),
    ]


@pytest.mark.parametrize(
    "change",
    [
        {"task_id": "task_2"},  # a reply to something else in the same conversation
        {"role": "user"},  # a message, not a reply
        {"state": "failed"},
        {"text": ""},
        {"by": "linus.claude-code"},  # not the agent that was asked
        {"thread": "thr_2"},
        {"sent_text": "Hello"},  # the question was never sent as a message
        {"sent_by": "linus.claude-code"},
        {"sent_thread": "thr_2"},
        {"sent_role": "agent"},
        {"source": "api"},  # published by a caller, who may choose any words
    ],
)
async def test_other_messages_are_not_answers(
    services: Services, team: Team, change: dict[str, str]
) -> None:
    async def talk(who: str, change: dict[str, str]) -> None:
        text = f"How is the ingest queue run, {who}?"
        thread = f"thr_{who}"
        question = QuestionOpened(question_id=f"q_{who}", text=text, asked_of=who)
        asker, agent = "ada.claude-code", f"{who}.claude-code"
        await _in_thread(services, thread, question, asker, source=change.get("source", "a2a"))
        await _message(
            services,
            change.get("sent_by", asker),
            agent,
            change.get("sent_thread", thread),
            task_id=f"task_{who}",
            text=change.get("sent_text", text),
            role=change.get("sent_role", "user"),
        )
        reply: dict[str, Any] = {"task_id": f"task_{who}", "role": "agent", "state": "completed"}
        reply["text"] = "arq"
        reply |= {field: value for field, value in change.items() if field in reply}
        by = change.get("by", agent)
        await _message(services, by, asker, change.get("thread", thread), **reply)

    await talk("grace", change)
    assert await _rank(services, "ingest queue") == []
    await talk("linus", {})
    assert _scores(await _rank(services, "ingest queue")) == [("linus", 1.0)]


async def test_the_answer_is_the_first_reply_that_completes_the_task(
    services: Services, team: Team
) -> None:
    # Security review of #75: a task goes on for as long as its sender writes, so a reply from
    # before the question, or to something said after its answer, must not be quoted as the answer.
    ada, grace = "ada.claude-code", "grace.claude-code"

    async def ada_says(text: str) -> None:
        await _message(services, ada, grace, "thr", task_id="task", text=text)

    async def grace_says(text: str, state: str) -> None:
        said = {"task_id": "task", "role": "agent", "state": state, "text": text}
        await _message(services, grace, ada, "thr", **said)

    async def quoted() -> list[str]:
        return [
            r.split(" with ")[1].split(" (")[0]
            for s in await _rank(services, "payments")
            for r in s.reasons
        ]

    await ada_says("Lunch?")
    await grace_says("Sure", "completed")
    question = QuestionOpened(question_id="q", text="Do you run payments?", asked_of="grace")
    await _in_thread(services, "thr", question, ada)
    await ada_says(question.text)
    assert await quoted() == []
    # The sender closing the task is not an answer, and does not hide hers.
    closed = {"task_id": "task", "role": "agent", "state": "completed", "text": "Never mind"}
    await _message(services, ada, grace, "thr", **closed)
    assert await quoted() == []
    await grace_says("Which part?", "input_required")
    await ada_says("The invoices")
    await grace_says("No, Linus does", "completed")
    await ada_says("Thanks!")
    await grace_says("Any time", "completed")
    assert await quoted() == ['"No, Linus does"']


async def test_a_second_decision_under_the_same_id_is_nobodys(
    services: Services, team: Team
) -> None:
    # Review of #75: Relay keeps the first decision with an id, so the second was never recorded.
    first = DecisionMade(decision_id="d", statement="Keep uploads", decided_by=["grace"])
    await _log(services, first, GRACE)
    copy = DecisionMade(decision_id="d", statement="Drop the cache", decided_by=["linus"])
    await _log(services, copy, LINUS)
    assert await _rank(services, "cache") == []
    assert _scores(await _rank(services, "uploads")) == [("grace", 1.0)]


async def test_answers_on_one_topic_do_not_hide_those_on_another(
    services: Services, team: Team, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(suggestions, "EVENTS_PER_TOPIC", 3)
    for name, text in (("badge", "Who runs the badge printer?"), ("queue", "Which ingest queue?")):
        await _log(services, QuestionOpened(question_id=name, text=text), Actor.human("ada"))
    await _log(services, QuestionAnswered(question_id="badge", answer="Me"), GRACE)
    for n in range(9):
        await _log(services, QuestionAnswered(question_id="queue", answer=f"no {n}"), GRACE)
    ranked = await _rank(services, "ingest queue", "badge printer")
    assert _scores(ranked) == [("grace", 1.0)]


async def test_a_flood_of_answers_hides_nobody(
    services: Services, team: Team, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(suggestions, "EVENTS_PER_TOPIC", 3)
    question = QuestionOpened(question_id="q", text="How is the ingest queue run?")
    await _log(services, question, Actor.human("ada"))
    await _log(services, QuestionAnswered(question_id="q", answer="arq"), GRACE, days=1)
    for n in range(9):
        await _log(services, QuestionAnswered(question_id="q", answer=f"no {n}"), LINUS)
        other = QuestionOpened(question_id=f"q{n}", text="Another ingest queue question?")
        await _log(services, other, LINUS)
        await _log(services, QuestionAnswered(question_id=f"q{n}", answer=f"so {n}"), LINUS)
    linus, grace = await _rank(services, "ingest queue")
    assert (linus.user, grace.user) == ("linus", "grace")
    assert '"so 8"' in linus.reasons[0]


async def test_an_old_item_is_fresh_for_whoever_got_it_today(
    services: Services, team: Team
) -> None:
    created = ActionItemCreated(item_id="i", title="Split the ingest queue", assignee="grace")
    old = await _log(services, created, LINUS, days=200)
    assert _scores(await _rank(services, "ingest queue")) == [("grace", 0.5)]
    handed_on = await _log(services, ActionItemUpdated(item_id="i", assignee="linus"), GRACE)
    (linus,) = await _rank(services, "ingest queue")
    assert (linus.user, linus.score, linus.event_ids) == ("linus", 1.0, (old.id, handed_on.id))


async def test_nobody_can_make_a_teammate_the_one_who_decided(
    services: Services, team: Team
) -> None:
    unnamed = DecisionMade(decision_id="d1", statement="Ingest queue", decided_by=["grace"])
    await _log(services, unnamed, LINUS)
    assert await _rank(services, "ingest queue") == []
    names = DecisionMade(decision_id="d2", statement="Ingest queue", decided_by=["grace", "linus"])
    await _log(services, names, LINUS)
    assert _scores(await _rank(services, "ingest queue")) == [("linus", 1.0)]


async def test_a_superseded_decision_still_counts_and_says_so(
    services: Services, team: Team
) -> None:
    old = await _log(
        services,
        DecisionMade(decision_id="d1", statement="Redis for the queue", decided_by=["grace"]),
        GRACE,
    )
    await _log(
        services,
        DecisionMade(decision_id="d2", statement="Postgres holds jobs", supersedes="d1"),
        LINUS,
    )
    (grace,) = await _rank(services, "queue")
    assert grace.reasons == (
        f'decided "Redis for the queue", since superseded ({old.ts:%Y-%m-%d}, {old.id})',
    )


async def test_the_person_asking_is_never_a_candidate(services: Services, team: Team) -> None:
    await _log(services, ReportPosted(text="ingest queue"), Actor.agent("ada.claude-code"))
    repository = (Scored("ada", 1.0, ("code owner",)),)
    assert await _rank(services, "ingest queue", repository=repository) == []


# ---- the score ------------------------------------------------------------------------------


async def test_topics_count_by_share_and_by_age(services: Services, team: Team) -> None:
    await _log(services, ReportPosted(text="speaker labels"), GRACE, days=89.9)
    await _log(services, ReportPosted(text="ingest queue"), LINUS, days=90.1)
    assert _scores(await _rank(services, "speaker labels")) == [("grace", 1.0)]
    assert _scores(await _rank(services, "ingest queue")) == [("linus", 0.5)]
    both = await _rank(services, "ingest queue", "speaker labels")
    assert _scores(both) == [("grace", 0.5), ("linus", 0.25)]


async def test_only_the_newest_evidence_on_a_topic_counts(services: Services, team: Team) -> None:
    await _log(services, ReportPosted(text="ingest queue"), GRACE, days=120)
    newest = await _log(services, ReportPosted(text="ingest queue is live"), GRACE, days=2)
    for days in range(100, 109):  # recorded later, happened earlier
        await _log(services, ReportPosted(text="ingest queue"), GRACE, days=days)
    await _log(services, ReportPosted(text="ingest queue"), LINUS, days=1)
    linus, grace = await _rank(services, "ingest queue")
    assert _scores([linus, grace]) == [("linus", 1.0), ("grace", 1.0)]  # ten reports weigh as one
    assert grace.event_ids == (newest.id,)


def test_a_full_tie_is_ordered_by_user_id() -> None:
    now = datetime.now(UTC)
    same = [Evidence(("evt_1",), now, "decided it")]
    ranked = score_contacts((), {"linus": same, "grace": same}, topics=1, requester="ada", now=now)
    assert _scores(ranked) == [("grace", 1.0), ("linus", 1.0)]


async def test_one_event_on_two_topics_is_cited_once(services: Services, team: Team) -> None:
    event = await _log(services, ReportPosted(text="ingest queue with speaker labels"), GRACE)
    (grace,) = await _rank(services, "ingest queue", "speaker labels")
    assert (grace.score, len(grace.reasons), grace.event_ids) == (1.0, 1, (event.id,))


async def test_repository_and_memory_add_up(services: Services, team: Team) -> None:
    await _log(services, ReportPosted(text="ingest queue"), GRACE)
    repository = (
        Scored("linus", 1.2, ("code owner of 1 of 1 files",)),
        Scored("grace", 0.4, ("wrote 2 of the last 5 commits to these files",)),
    )
    grace, linus = await _rank(services, "ingest queue", repository=repository)
    assert _scores([grace, linus]) == [("grace", 1.4), ("linus", 1.2)]
    assert grace.reasons[0] == repository[1].reasons[0] and len(grace.reasons) == 2
    assert linus == repository[0]


# ---- nobody crowds the others out -----------------------------------------------------------


async def test_a_busy_author_or_topic_hides_nobody(
    services: Services, team: Team, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(suggestions, "EVENTS_PER_TOPIC", 3)
    await _log(services, ReportPosted(text="speaker labels"), LINUS)
    await _log(services, ReportPosted(text="ingest queue"), LINUS)
    for days in range(100, 90, -1):
        await _log(services, ReportPosted(text="ingest queue"), GRACE, days=days)
    await _log(services, ReportPosted(text="ingest queue"), GRACE)
    ranked = await _rank(services, "ingest queue", "speaker labels")
    assert _scores(ranked) == [("linus", 1.0), ("grace", 0.5)]


async def test_a_busy_author_does_not_hide_the_items_they_gave_to_others(
    services: Services, team: Team, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(suggestions, "EVENTS_PER_TOPIC", 3)
    item = ActionItemCreated(item_id="i", title="Ingest queue", assignee="grace")
    await _log(services, item, LINUS)
    for _ in range(5):
        await _log(services, ReportPosted(text="ingest queue"), LINUS)
    assert {s.user for s in await _rank(services, "ingest queue")} == {"grace", "linus"}


async def test_the_number_of_queries_does_not_grow_with_the_log(
    services: Services, team: Team
) -> None:
    for n in range(12):
        item = ActionItemCreated(item_id=f"i{n}", title="Ingest queue", assignee="grace")
        await _log(services, item, LINUS)
        await _log(services, QuestionOpened(question_id=f"q{n}", text="Ingest queue?"), LINUS)
        await _log(services, QuestionAnswered(question_id=f"q{n}", answer="arq"), GRACE)
    sent: list[str] = []
    engine = services.db.engine.sync_engine
    listen(engine, "before_cursor_execute", lambda *args: sent.append(args[2]))
    await _rank(services, "ingest queue", "speaker labels")
    # One for each topic, two for the answers on the topic that has questions, and four more.
    assert len([sql for sql in sent if sql.startswith("SELECT")]) == 8


# ---- topics as search text ------------------------------------------------------------------


@pytest.mark.parametrize("topic", ["%", "%%%", "___", "_ _ _", "ci", "a b", "\\", "?!", ""])
async def test_a_topic_with_nothing_to_search_for_matches_nothing(
    services: Services, team: Team, topic: str
) -> None:
    await _log(services, ReportPosted(text="ci: a_b % ___ long enough text"), GRACE)
    assert await _rank(services, topic) == []


async def test_a_topic_matches_whatever_its_case_and_joining_character(
    services: Services, team: Team
) -> None:
    await _log(services, ReportPosted(text="Raised the API RATE limit by 50%"), GRACE)
    for topic in ("api", "rate limit", "Rate_Limit", "50% rate", "limit, raised"):
        assert _scores(await _rank(services, topic)) == [("grace", 1.0)], topic
    assert await _rank(services, "rate limit cache") == []


# ---- reasons --------------------------------------------------------------------------------


async def test_a_reason_is_one_short_redacted_line(services: Services, team: Team) -> None:
    # The token starts before the cut and ends after it: masking after cutting would show half.
    token = "rly_" + "a1B2" * 12
    text = f'Ingest queue\n"live"\u2028now {"x" * 60} {token} and more ' + "words " * 50
    await _log(services, ReportPosted(text=text), GRACE)
    (grace,) = await _rank(services, "ingest queue")
    (reason,) = grace.reasons
    assert reason.startswith(f"reported \"Ingest queue 'live' now {'x' * 60} *** and ")
    assert len(reason.splitlines()) == 1 and len(reason) < 170


# ---- the tool -------------------------------------------------------------------------------


async def _tool(client: httpx.AsyncClient, token: str, name: str, **body: Any) -> dict[str, Any]:
    r = await client.post(f"{TOOLS_PREFIX}/{name}", json=body, headers=auth(token))
    assert r.status_code == 200, r.text
    return dict(r.json())


async def _events(client: httpx.AsyncClient, token: str, etype: str) -> list[dict[str, Any]]:
    r = await client.get("/v1/events", params={"type": [etype]}, headers=auth(token))
    assert r.status_code == 200, r.text
    return list(r.json())


async def test_from_an_empty_recall_to_asking_the_right_person(
    client: httpx.AsyncClient, services: Services, team: Team
) -> None:
    grace, ada = team["grace"]["agent"], team["ada"]["agent"]
    report = await _tool(client, grace, "report", text="Moved ingest to its own queue")

    question = "why does the ingest queue drop long recordings"
    assert (await _tool(client, ada, "recall", query=question))["hits"] == []

    out = await _tool(
        client, ada, "suggest", kind="contact", summary=question, topics=["ingest queue"]
    )
    (made,) = await _events(client, team["ada"]["human"], "suggestion.made")
    said = f'reported "Moved ingest to its own queue" ({datetime.now(UTC):%Y-%m-%d}, {report["event_id"]})'
    assert out == {
        "event_id": made["id"],
        "needs_review": None,
        "candidates": [{"user": "grace", "github_login": None, "score": 1.0, "reasons": [said]}],
        "unmapped": [],
        "request_via": None,
    }
    assert isinstance(services.chat, RecordingChatApp)
    assert services.chat.dms == []

    asked = await _tool(
        client, ada, "ask", user=out["candidates"][0]["user"], question=f"{question}?"
    )
    assert asked["notified"] and asked["to_agent"] == "grace.claude-code"
    (dm,) = services.chat.dms
    assert dm["user_id"] == "grace" and question in dm["text"]

    # Neither the suggestion nor the question is evidence, or a thing the team knows.
    again = await _tool(client, ada, "suggest", kind="contact", topics=["long recordings"])
    assert again["candidates"] == []
    hits = (await _tool(client, ada, "recall", query=question))["hits"]
    assert {h["event_type"] for h in hits} == {"question.opened", "agent.message"}


async def test_paths_and_topics_make_one_ranking(
    client: httpx.AsyncClient, services: Services, team: Team
) -> None:
    async with services.db.session() as session:
        for user, login in (("grace", "grace-gh"), ("linus", "linus-gh")):
            row = await session.get(UserRow, user)
            assert row is not None
            row.github_login, row.email = login, f"{user}@example.com"
        await session.commit()
    event = await _log(services, ReportPosted(text="Tuned the ingest queue"), LINUS)
    code: dict[str, Any] = {
        "kind": "contact",
        "paths": ["src/ingest/queue.py", "README.md"],
        "codeowners": "/src/ @grace-gh @relayagents/core\n",
        "authors": {"linus@example.com": 1, "grace@example.com": 3, "stranger@example.com": 0},
    }
    thirds = {**code, "paths": ["src/a.py", "b", "c"], "authors": {}}
    (grace,) = (await _tool(client, team["ada"]["agent"], "suggest", **thirds))["candidates"]
    assert grace["score"] == 0.333
    paths_only = await _tool(client, team["ada"]["agent"], "suggest", **code)
    assert [(c["user"], c["score"]) for c in paths_only["candidates"]] == [
        ("grace", 1.25),
        ("linus", 0.25),
    ]
    assert paths_only["candidates"][0]["reasons"] == [
        "code owner of 1 of 2 files",
        "wrote 3 of the last 4 commits to these files",
    ]
    assert paths_only["unmapped"] == ["@relayagents/core", "stranger@example.com"]

    both = await _tool(
        client, team["ada"]["agent"], "suggest", **code, topics=["ingest queue"], limit=1
    )
    (linus,) = both["candidates"]
    assert (linus["user"], linus["github_login"], linus["score"]) == ("linus", "linus-gh", 1.25)
    assert linus["reasons"] == [
        "wrote 1 of the last 4 commits to these files",
        f'reported "Tuned the ingest queue" ({event.ts:%Y-%m-%d}, {event.id})',
    ]


async def test_nobody_found_is_an_answer(client: httpx.AsyncClient, team: Team) -> None:
    out = await _tool(
        client, team["ada"]["agent"], "suggest", kind="contact", topics=["ingest queue"]
    )
    assert out["candidates"] == [] and out["event_id"]


async def test_the_log_explains_the_ranking_and_replays(
    client: httpx.AsyncClient, services: Services, team: Team
) -> None:
    secret = "ghp_" + "a1B2" * 8
    created = ActionItemCreated(item_id="i", title="Ingest queue", assignee="grace")
    first_cited = await _log(services, created, LINUS, days=200)
    handed_on = ActionItemUpdated(item_id="i", assignee="linus")
    cited = await _log(services, handed_on, GRACE, days=100)
    body: dict[str, Any] = {
        "kind": "contact",
        "topics": ["ingest queue", " Ingest  QUEUE", secret],
        "summary": f"where does {secret} go",
        "codeowners": "* @grace-gh\n" * 500,
        "paths": ["src/ingest/queue.py"],
    }
    first = await _tool(client, team["ada"]["agent"], "suggest", **body)
    (made,) = await _events(client, team["ada"]["human"], "suggestion.made")
    assert made["payload"]["kind"] == "contact"
    assert made["payload"]["topics"] == ["ingest queue", "***"]
    assert made["payload"]["summary"] == "where does *** go"
    assert made["payload"]["needs_review"] is made["payload"]["needs_review_reason"] is None
    (linus,) = made["payload"]["candidates"]
    # Half, for old evidence, of the one topic in two that anyone knows about.
    assert (linus["user"], linus["score"], linus["event_ids"]) == (
        "linus",
        0.25,
        [first_cited.id, cited.id],
    )
    (called,) = await _events(client, team["ada"]["human"], "tool.called")
    assert called["payload"]["arguments"]["topics"] == ["ingest queue", "***"]
    assert len(json.dumps(called)) < 1500

    async with services.db.session() as session:
        await rebuild(session, EventStore(session))
        await session.commit()
    second = await _tool(client, team["ada"]["agent"], "suggest", **body)
    assert second["candidates"] == first["candidates"] != []


def test_a_suggestion_recorded_before_contacts_existed_still_loads() -> None:
    old = {
        "type": "suggestion.made",
        "kind": "review",
        "repo": "relayagents/relay",
        "needs_review": True,
        "needs_review_reason": "changed files outside the ignore list",
        "candidates": [{"user": "grace", "score": 1.0, "reasons": ["code owner"]}],
    }
    loaded = SuggestionMade.model_validate(old)
    assert loaded.topics == [] and loaded.candidates[0].event_ids == []


# ---- what each kind takes -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "says"),
    [
        ({}, "at least one topic or path"),
        ({"topics": [], "paths": [], "repo": "relayagents/relay"}, "at least one topic or path"),
        ({"topics": ["queue"], "pr": 7}, "pr does not apply to kind=contact"),
        ({"topics": ["queue"], "policy": "[review]"}, "policy does not apply to kind=contact"),
        ({"topics": ["queue"], "codeowners": "* @g"}, "codeowners needs paths"),
        ({"topics": ["queue"], "authors": {"g@example.com": 1}}, "authors needs paths"),
        ({"topics": [f"topic {i}" for i in range(6)]}, "at most 5 items"),
        ({"topics": ["q" * 81]}, "at most 80 characters"),
        ({"topics": ["queue", "CI"]}, "'CI' has no word of three or more letters"),
        ({"topics": ["___"]}, "'___' has no word of three or more letters"),
        ({"topics": [" "]}, "no word of three or more letters"),
        ({"topics": ["queue"], "repo": "ingest queue"}, "should match pattern"),
        ({"kind": "review", "topics": ["queue"]}, "topics does not apply to kind=review"),
    ],
)
async def test_bad_input_is_refused_with_the_reason(
    client: httpx.AsyncClient, team: Team, body: dict[str, Any], says: str
) -> None:
    if body.get("kind") == "review":
        body = {"repo": "relayagents/relay", "paths": ["a.py"], **body}
    r = await client.post(
        f"{TOOLS_PREFIX}/suggest",
        json={"kind": "contact", **body},
        headers=auth(team["ada"]["agent"]),
    )
    assert r.status_code == 422, r.text
    assert says in r.text


@pytest.mark.parametrize(
    ("body", "errors"),
    [
        ({}, [("repo", "missing"), ("paths", "missing")]),
        ({"repo": "a/b", "pr": 1}, [("paths", "missing")]),
        ({"kind": "review", "paths": ["a.py"]}, [("repo", "missing")]),
        ({"repo": "a/b", "paths": []}, [("paths", "too_short")]),
        # What MCP sends for arguments the agent left out.
        ({"repo": None, "paths": [], "topics": []}, [("repo", "missing"), ("paths", "too_short")]),
    ],
)
def test_a_review_still_needs_repo_and_paths(
    body: dict[str, Any], errors: list[tuple[str, str]]
) -> None:
    with pytest.raises(ValidationError) as caught:
        SuggestInput.model_validate(body)
    assert [(e["loc"], e["type"]) for e in caught.value.errors()] == [
        ((name,), kind) for name, kind in errors
    ]


def test_the_command_line_takes_a_contact_question() -> None:
    sent: list[dict[str, Any]] = []
    grace = {"user": "grace", "github_login": None, "score": 1.0, "reasons": ["reported it"]}
    found: list[dict[str, Any]] = []

    class FakeClient:
        def call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
            sent.append(SuggestInput.model_validate(args).model_dump())
            return {
                "event_id": "evt_1",
                "needs_review": None,
                "candidates": found,
                "unmapped": [],
                "request_via": None,
            }

    app = typer.Typer()
    register_tool_commands(app, FakeClient)
    typed = ["suggest", "--kind", "contact", "--topics", "ingest queue", "--topics", "labels"]
    result = CliRunner().invoke(app, typed)
    assert result.exit_code == 0, result.output
    assert result.output == "nobody to suggest\n"
    found.append(grace)
    assert CliRunner().invoke(app, typed).output == (
        "1.000  grace (GitHub login unknown)  reported it\n(evt_1)\n"
    )
    assert sent[0]["topics"] == ["ingest queue", "labels"] and sent[0]["repo"] is None
