"""Read-only GitHub REST adapter for the worker. No user credentials or writes."""

from __future__ import annotations

import base64
import re
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any

import httpx

from relayagents.core.protocols import PullRequest, RepositoryChanges
from relayagents.core.repo_policy import MAX_POLICY_CHARS


def canonical_repo(value: str) -> str:
    repo = value.strip().lower()
    if not re.fullmatch(r"[a-z0-9-]{1,39}/[a-z0-9_.-]{1,100}", repo) or repo.split("/")[1] in {
        ".",
        "..",
    }:
        raise ValueError("expected a GitHub repository as owner/name")
    return repo


class GitHub:
    def __init__(self, client: httpx.AsyncClient) -> None:
        self.client = client

    async def _get(self, path: str, **params: str | int) -> httpx.Response:
        # Never forward the worker token to URLs from Link, download_url or a redirect.
        response = await self.client.get(
            f"https://api.github.com/repos/{path}", params=params, follow_redirects=False
        )
        return response.raise_for_status()

    async def _items(self, path: str, **params: str) -> AsyncIterator[dict[str, Any]]:
        page = 1
        while True:
            response = await self._get(path, **params, page=page, per_page=100)
            for item in response.json():
                yield item
            if "next" not in response.links:
                break
            page += 1

    async def _policy(self, repo: str) -> str | None:
        try:
            response = await self._get(f"{repo}/contents/.relay/policy.toml")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise
            # GitHub also uses 404 for inaccessible content. Check Contents permission
            # before treating this as an absent policy.
            await self._get(f"{repo}/contents")
            return None
        data = response.json()
        if (
            not isinstance(data, dict)
            or data.get("encoding") != "base64"
            or data["size"] > 4 * MAX_POLICY_CHARS
        ):
            raise ValueError("unreadable or oversized .relay/policy.toml")
        return base64.b64decode("".join(data["content"].split()), validate=True).decode("utf-8")

    async def changes(self, repo: str, since: datetime | None) -> RepositoryChanges:
        repo = canonical_repo(repo)
        policy = await self._policy(repo)
        pulls: dict[int, PullRequest] = {}
        # List pulls has no since parameter. Read newest first, including ties at
        # the watermark. A PR moving between pages can occur twice.
        async for item in self._items(
            f"{repo}/pulls", state="all" if since else "open", sort="updated", direction="desc"
        ):
            updated = datetime.fromisoformat(item["updated_at"])
            if since and updated < since:
                break
            author = item["user"]
            number = int(item["number"])
            if not author or author["type"] == "Bot" or number in pulls:
                continue
            path = f"{repo}/pulls/{number}"
            closed_by = None
            if item["merged_at"]:
                actor = (await self._get(path)).json().get("merged_by")
                closed_by = actor and actor["login"]
            elif item["closed_at"]:
                actor = (await self._get(f"{repo}/issues/{number}")).json().get("closed_by")
                closed_by = actor and actor["login"]
            paths = {file["filename"] async for file in self._items(f"{path}/files")}
            pulls[number] = PullRequest(
                number=number,
                author=author["login"],
                title=item["title"],
                draft=item["draft"],
                paths=sorted(paths),
                created_at=item["created_at"],
                updated_at=updated,
                closed_at=item["closed_at"],
                merged_at=item["merged_at"],
                closed_by=closed_by,
            )
        return RepositoryChanges(pulls=list(pulls.values()), policy=policy)
