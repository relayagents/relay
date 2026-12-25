"""The read-only GitHub adapter: what it asks for, and which failures stop a poll."""

from __future__ import annotations

import base64
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from relayagents.connectors.github.watcher import GitHub, RateLimitError, canonical_repo
from relayagents.core.protocols import RepositoryChanges
from relayagents.core.repo_policy import RepoPolicy

NOW = datetime(2026, 12, 10, tzinfo=UTC)
NEXT = {"Link": '<https://elsewhere.example/page2>; rel="next"'}
Handler = Callable[[httpx.Request], httpx.Response]


def item(number: int, **changes: Any) -> dict[str, Any]:
    return {
        "number": number,
        "user": {"login": "Ada", "type": "User"},
        "title": "Title",
        "draft": False,
        "updated_at": NOW.isoformat(),
        "created_at": NOW.isoformat(),
        "merged_at": None,
        "closed_at": None,
        **changes,
    }


def github(
    *items: dict[str, Any], policy: httpx.Response | None = None, files: Handler | None = None
) -> Handler:
    """GitHub as the documented token sees it: pull requests and contents, and no issues."""

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.github.com"
        path = request.url.path
        if path.endswith("/policy.toml"):
            return policy or httpx.Response(404)
        if path.endswith("/pulls"):
            return httpx.Response(200, json=list(items))
        if path.endswith("/files"):
            return files(request) if files else httpx.Response(200, json=[{"filename": "a"}])
        if path.endswith("/contents"):
            return httpx.Response(200, json=[])
        return httpx.Response(403, json={"message": "Resource not accessible"})

    return handler


async def read(handler: Handler, since: datetime | None = NOW) -> RepositoryChanges:
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        return await GitHub(client).changes("Org/Repo", since)


def policy_file(text: str, **changes: Any) -> httpx.Response:
    content = base64.encodebytes(text.encode()).decode()  # GitHub wraps the lines
    return httpx.Response(
        200, json={"content": content, "encoding": "base64", "size": len(text), **changes}
    )


async def test_changes_paginated_and_inclusive() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        first = request.url.params.get("page") == "1"
        if request.url.path.endswith("/pulls"):
            assert request.url.params["state"] == "all"
            assert request.url.params["sort"] == "updated"
            if first:
                bot = item(5, user={"login": "bot", "type": "Bot"})
                return httpx.Response(200, json=[item(1), bot], headers=NEXT)
            old = item(9, updated_at="2020-01-01T00:00:00Z")
            return httpx.Response(200, json=[item(1), item(2), old, item(3)])
        if request.url.path.endswith("/files"):
            names = [{"filename": "z"}] if first else [{"filename": "a"}]
            return httpx.Response(200, json=names, headers=NEXT if first else {})
        return github()(request)

    changes = await read(handler)
    assert [(p.number, p.paths) for p in changes.pulls] == [(1, ["a", "z"]), (2, ["a", "z"])]


async def test_a_renamed_file_counts_under_both_names() -> None:
    """Someone else may still be editing it under the old one."""
    renamed = {"filename": "new.py", "previous_filename": "old.py", "status": "renamed"}
    files = httpx.Response(200, json=[renamed, {"filename": "a"}])
    changes = await read(github(item(1), files=lambda _: files))
    assert changes.pulls[0].paths == ["a", "new.py", "old.py"]


async def test_a_closed_pull_request_needs_no_further_request() -> None:
    """Closing without merging once asked /issues/{n} for who closed it. The documented token may
    not read issues, so that one 403 stopped the repository for good. The files are not read
    either: a closed pull request cannot overlap with anything."""

    def files(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"read {request.url}")

    closed = item(2, closed_at=NOW.isoformat())
    merged = item(3, closed_at=NOW.isoformat(), merged_at=NOW.isoformat())
    changes = await read(github(closed, merged, files=files))
    assert [(p.number, p.paths) for p in changes.pulls] == [(2, None), (3, None)]
    assert [bool(p.merged_at) for p in changes.pulls] == [False, True]


@pytest.mark.parametrize("status", [403, 404, 422, 500, 502])
async def test_unreadable_files_do_not_stop_the_other_pull_requests(status: int) -> None:
    def files(request: httpx.Request) -> httpx.Response:
        broken = "/pulls/1/" in request.url.path
        return httpx.Response(status) if broken else httpx.Response(200, json=[{"filename": "a"}])

    changes = await read(github(item(1), item(2), files=files))
    assert [(p.number, p.paths) for p in changes.pulls] == [(1, None), (2, ["a"])]


async def test_an_expired_token_is_not_one_pull_requests_problem() -> None:
    with pytest.raises(httpx.HTTPStatusError):
        await read(github(item(1), files=lambda _: httpx.Response(401)))


@pytest.mark.parametrize("status", [401, 403, 404, 500, 302])
async def test_policy_read_error_is_not_a_default(status: int) -> None:
    with pytest.raises(httpx.HTTPStatusError):
        await read(lambda _: httpx.Response(status))


async def test_a_token_that_cannot_read_contents_is_not_a_missing_policy() -> None:
    """GitHub answers 404 for both, and taking the default would override a repository's choice."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404) if "/contents" in request.url.path else github()(request)

    with pytest.raises(httpx.HTTPStatusError):
        await read(handler)


async def test_the_token_does_not_follow_a_redirect() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/pulls"):
            return httpx.Response(301, headers={"Location": "https://elsewhere.example/pulls"})
        return github()(request)  # refuses any other host

    with pytest.raises(httpx.HTTPStatusError):
        await read(handler)


async def test_first_poll_reads_open_pull_requests_and_a_missing_policy_is_the_default() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/pulls"):
            assert request.url.params["state"] == "open"
        return github()(request)

    assert (await read(handler, None)).policy == RepoPolicy()


async def test_policy_is_read_from_the_file() -> None:
    policy = (await read(github(policy=policy_file('[overlap]\nmode = "off"\n')))).policy
    assert policy is not None and policy.overlap.mode == "off"


@pytest.mark.parametrize(
    "response",
    [
        policy_file('[overlap]\nmode = "of"'),
        policy_file("not toml ["),
        policy_file("#" * 20_001),
        policy_file("", encoding="none"),  # GitHub's answer for a file over 1 MB
        httpx.Response(200, json=[{"name": "a directory"}]),
        httpx.Response(200, json={"type": "submodule"}),
    ],
)
async def test_an_invalid_policy_does_not_stop_the_repository(response: httpx.Response) -> None:
    changes = await read(github(item(1), policy=response))
    assert changes.policy is None and [p.number for p in changes.pulls] == [1]


@pytest.mark.parametrize("status", [403, 429])
@pytest.mark.parametrize(
    "headers, message, wait",
    [
        ({"retry-after": "90"}, "", 90),
        ({"retry-after": "90", "x-ratelimit-remaining": "0", "x-ratelimit-reset": "0"}, "", 90),
        ({"x-ratelimit-remaining": "0", "x-ratelimit-reset": "+600"}, "", 600),
        ({"x-ratelimit-remaining": "9"}, "You have exceeded a secondary rate limit.", 0),
    ],
)
async def test_rate_limits_say_how_long_to_wait(
    status: int, headers: dict[str, str], message: str, wait: int
) -> None:
    if headers.get("x-ratelimit-reset") == "+600":
        headers = headers | {"x-ratelimit-reset": str(int(time.time()) + 600)}
    limited = httpx.Response(status, headers=headers, json={"message": message})
    with pytest.raises(RateLimitError) as exc:
        await read(github(item(1), files=lambda _: limited))
    assert exc.value.wait_s == pytest.approx(wait, abs=5)


async def test_a_429_without_headers_is_a_rate_limit_and_a_plain_403_is_not() -> None:
    with pytest.raises(RateLimitError):
        await read(lambda _: httpx.Response(429))
    forbidden = httpx.Response(
        403, headers={"x-ratelimit-remaining": "4999"}, json={"message": "Resource not accessible"}
    )
    with pytest.raises(httpx.HTTPStatusError):
        await read(lambda _: forbidden)


@pytest.mark.parametrize("repo", ["org/..", "org/repo?", "org/repo/other", "bad"])
def test_repo_name(repo: str) -> None:
    with pytest.raises(ValueError):
        canonical_repo(repo)
