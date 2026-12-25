"""Executed inside relay-api by scripts/compose-smoke.sh after service health checks."""

import json
import subprocess
import time
from pathlib import Path

import httpx


def meeting_flow(client: httpx.Client) -> None:
    transcript = Path("/tmp/transcript.json").read_bytes()
    upload = client.post(
        "/v1/meetings",
        data={"title": "Retrieval sync", "participants": "ada,grace,linus"},
        files={"transcript": ("transcript.json", transcript, "application/json")},
    )
    assert upload.status_code == 202, upload.status_code
    meeting = upload.json()["id"]
    deadline = time.monotonic() + 60
    while True:
        current = client.get(f"/v1/meetings/{meeting}").raise_for_status().json()
        if current["status"] == "done":
            break
        if current["status"] == "failed" or time.monotonic() >= deadline:
            raise RuntimeError(f"Extraction did not finish: {current}")
        time.sleep(0.5)

    events = client.get("/v1/events", params={"thread": meeting}).raise_for_status().json()
    assert events[0]["type"] == "meeting.started"
    segments = [e["payload"]["segment_id"] for e in events if e["type"] == "transcript.segment"]
    assert segments == [s["segment_id"] for s in json.loads(transcript)["segments"]]
    assert any(
        e["type"] == "decision.made"
        and "pgvector" in e["payload"]["statement"]
        and e["provenance"]["segment_ids"] == ["seg_0004"]
        for e in events
    )
    assert any(
        e["type"] == "action_item.created"
        and e["payload"]["assignee"] == "grace"
        and e["provenance"]["segment_ids"] == ["seg_0005"]
        for e in events
    )
    print("Transcript processed by worker with decision and action item provenance")


def approval_flow(client: httpx.Client, agent_token: str) -> None:
    agent = {"Authorization": f"Bearer {agent_token}"}
    request = (
        client.post(
            "/v1/tools/request_approval",
            headers=agent,
            json={
                "action": "Review cache change",
                "action_type": "github.issue.create",
                "wait": False,
            },
        )
        .raise_for_status()
        .json()
    )
    assert request["status"] == "pending"
    approval = request["approval_id"]
    url = f"/v1/approvals/{approval}/resolve"
    decision = {"decision": "approved"}
    assert client.post(url, json=decision, headers=agent).status_code == 403
    assert client.post(url, json=decision).raise_for_status().json()["status"] == "approved"
    events = client.get("/v1/events", params={"thread": approval}).raise_for_status().json()
    assert [e["type"] for e in events] == ["approval.requested", "approval.resolved"]
    assert events[1]["actor"] == {"kind": "human", "id": "ada"}
    assert events[1]["provenance"]["parent_event_ids"] == [events[0]["id"]]
    print("Agent request and human-only approval verified")


def main() -> None:
    if not __debug__:
        raise RuntimeError("Smoke checks require Python assertions")
    user = json.loads(subprocess.check_output(["relay", "add-user", "ada", "--json"]))
    with httpx.Client(
        base_url="http://127.0.0.1:8000",
        headers={"Authorization": "Bearer " + user["human_token"]},
        timeout=10,
    ) as client:
        health = client.get("/health").raise_for_status().json()
        assert health["db"] and health["redis"] and not health["slack_configured"]
        # what `relay setup-agent claude-code --write` sends (ADR-0011: add-user provisions no agent)
        agent = client.post(
            "/v1/tokens",
            json={"label": "smoke", "actor_kind": "agent", "harness": "claude-code"},
        )
        meeting_flow(client)
        approval_flow(client, agent.raise_for_status().json()["token"])


if __name__ == "__main__":
    main()
