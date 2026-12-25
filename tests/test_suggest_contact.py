"""Who to ask (ADR-0015): evidence from the event log, and ranking the people it points to."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.event import listen

from relayagents.core import suggestions
from relayagents.core.events import (
    ActionItemClosed,
    ActionItemCreated,
    ActionItemUpdated,
    Actor,
    DecisionMade,
    Event,
    Payload,
    QuestionAnswered,
    QuestionOpened,
    ReportPosted,
    Source,
    StandupPosted,
    TranscriptSegment,
)
from relayagents.core.projections import apply
from relayagents.core.store import EventStore
from relayagents.core.suggestions import Evidence, Scored, score_contacts, topic_evidence
from relayagents.tools.context import Services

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
            LINUS,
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
    created = await _log(
        services, ActionItemCreated(item_id="i", title="Ingest queue", assignee="grace"), GRACE
    )
    await _log(services, ActionItemUpdated(item_id="i", assignee="linus"), GRACE)
    (linus,) = await _rank(services, "ingest queue")
    assert (linus.user, linus.event_ids) == ("linus", (created.id,))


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
    same = [Evidence("evt_1", now, "decided it")]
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
    sent: list[str] = []
    engine = services.db.engine.sync_engine
    listen(engine, "before_cursor_execute", lambda *args: sent.append(args[2]))
    await _rank(services, "ingest queue", "speaker labels")
    assert len([sql for sql in sent if sql.startswith("SELECT")]) == 5  # two topics and three more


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
