from datetime import UTC, datetime

import httpx
import pytest

from relayagents.connectors.github.watcher import GitHub, canonical_repo

NOW = datetime(2026, 12, 10, tzinfo=UTC)


async def test_changes_paginated_and_inclusive():
    def handler(request):
        assert request.url.host == "api.github.com"
        path = request.url.path
        params = request.url.params
        link = {"Link": '<https://elsewhere.example/page2>; rel="next"'}
        if path.endswith("policy.toml"):
            return httpx.Response(
                200, json={"content": "W292ZXJsYXBd\n", "encoding": "base64", "size": 9}
            )
        if path.endswith("pulls"):
            assert params["state"] == "all" and params["sort"] == "updated"
            item = dict(
                number=1,
                user={"login": "Ada", "type": "User"},
                title="Title",
                draft=False,
                updated_at=NOW.isoformat(),
                created_at=NOW.isoformat(),
                merged_at=None,
                closed_at=None,
            )
            if params["page"] == "1":
                return httpx.Response(
                    200, json=[item, dict(item, number=5, user={"type": "Bot"})], headers=link
                )
            return httpx.Response(
                200,
                json=[
                    item,
                    dict(item, number=2, closed_at=NOW.isoformat()),
                    dict(item, number=3, closed_at=NOW.isoformat(), merged_at=NOW.isoformat()),
                    {"updated_at": "2020-01-01T00:00:00Z"},
                ],
            )
        if path.endswith("/issues/2"):
            return httpx.Response(200, json={"closed_by": {"login": "Grace"}})
        if path.endswith("/pulls/3"):
            return httpx.Response(200, json={"merged_by": {"login": "Linus"}})
        assert path.endswith("/files")
        if params["page"] == "1":
            return httpx.Response(200, json=[{"filename": "z"}], headers=link)
        return httpx.Response(200, json=[{"filename": "a"}])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        changes = await GitHub(client).changes("Org/Repo", NOW)
    assert changes.policy == "[overlap]"
    assert [p.closed_by for p in changes.pulls] == [None, "Grace", "Linus"]
    assert all(p.paths == ["a", "z"] for p in changes.pulls)


@pytest.mark.parametrize("status", [403, 404, 500, 302])
async def test_policy_read_error_is_not_a_default(status):
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(status))
    ) as client:
        with pytest.raises(httpx.HTTPStatusError):
            await GitHub(client).changes("org/repo", None)


async def test_initial_poll_without_policy():
    def handler(request):
        if request.url.path.endswith("policy.toml"):
            return httpx.Response(404)
        if request.url.path.endswith("pulls"):
            assert request.url.params["state"] == "open"
        return httpx.Response(200, json=[])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert (await GitHub(client).changes("org/repo", None)).policy is None


@pytest.mark.parametrize("repo", ["org/..", "org/repo?", "org/repo/other", "bad"])
def test_repo_name(repo):
    with pytest.raises(ValueError):
        canonical_repo(repo)
