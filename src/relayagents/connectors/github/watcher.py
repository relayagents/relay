"""Read-only GitHub REST adapter for the worker. No user credentials or writes."""

from __future__ import annotations

import base64
import re
import time
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any

import httpx
import structlog

from relayagents.core.protocols import PullRequest, RepositoryChanges
from relayagents.core.repo_policy import RepoPolicy, parse_policy

log = structlog.get_logger()


class RateLimitError(Exception):
    """GitHub wants no more requests with this token for ``wait_s`` seconds (0: it did not say)."""

    def __init__(self, wait_s: float) -> None:
        super().__init__(f"GitHub rate limit, asked to wait {wait_s:.0f}s")
        self.wait_s = wait_s


def canonical_repo(value: str) -> str:
    repo = value.strip().lower()
    if not re.fullmatch(r"[a-z0-9-]{1,39}/[a-z0-9_.-]{1,100}", repo) or repo.split("/")[1] in {
        ".",
        "..",
    }:
        raise ValueError("expected a GitHub repository as owner/name")
    return repo


def _rate_limit(response: httpx.Response) -> RateLimitError | None:
    """Primary and secondary limits both answer 403 or 429. A 403 with none of the signs below is
    a missing permission. https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api
    """
    if response.status_code not in (403, 429):
        return None
    headers = response.headers
    if "retry-after" in headers:
        return RateLimitError(float(headers["retry-after"]))
    if headers.get("x-ratelimit-remaining") == "0":
        return RateLimitError(max(0.0, float(headers.get("x-ratelimit-reset", 0)) - time.time()))
    if response.status_code == 429 or "rate limit" in response.text.lower():
        return RateLimitError(0)
    return None


class GitHub:
    def __init__(self, client: httpx.AsyncClient) -> None:
        self.client = client

    async def _get(self, path: str, **params: str | int) -> httpx.Response:
        # Never forward the worker token to URLs from Link, download_url or a redirect.
        response = await self.client.get(
            f"https://api.github.com/repos/{path}", params=params, follow_redirects=False
        )
        if limited := _rate_limit(response):
            raise limited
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

    async def _policy(self, repo: str) -> RepoPolicy | None:
        """None when the file is there but is not a valid policy."""
        try:
            response = await self._get(f"{repo}/contents/.relay/policy.toml")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise
            # GitHub also uses 404 for inaccessible content. Check Contents permission
            # before treating this as an absent policy.
            await self._get(f"{repo}/contents")
            return RepoPolicy()
        try:
            data = response.json()
            if not isinstance(data, dict) or data.get("encoding") != "base64":
                raise ValueError(".relay/policy.toml is not a regular file under 1 MB")
            return parse_policy(base64.b64decode(data["content"]).decode())
        except ValueError as exc:
            log.warning("watcher.invalid_policy", repo=repo, error=str(exc))
            return None

    async def _paths(self, repo: str, number: int) -> list[str] | None:
        """None when GitHub cannot list this pull request's files, which it refuses to do for some
        very large ones. That must not stop the rest of the repository."""
        try:
            files = self._items(f"{repo}/pulls/{number}/files")
            # A renamed file counts under both names: someone else may be editing the old one.
            names = {file.get(k) async for file in files for k in ("filename", "previous_filename")}
            return sorted(filter(None, names))
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 401:
                raise  # the token expired: nothing else will work either
            log.warning(
                "watcher.files_unreadable", repo=repo, pr=number, status=exc.response.status_code
            )
            return None

    async def changes(self, repo: str, since: datetime | None) -> RepositoryChanges:
        repo = canonical_repo(repo)
        policy = await self._policy(repo)
        pulls: dict[int, PullRequest] = {}
        # List pulls has no since parameter. Read newest first, including ties at
        # the watermark. A PR moving between pages occurs twice: the later answer counts.
        async for item in self._items(
            f"{repo}/pulls", state="all" if since else "open", sort="updated", direction="desc"
        ):
            updated = datetime.fromisoformat(item["updated_at"])
            if since and updated < since:
                break
            author = item["user"]
            number = int(item["number"])
            if not author or author["type"] == "Bot":
                continue
            pulls[number] = PullRequest(
                number=number,
                author=author["login"],
                title=item["title"],
                draft=item["draft"],
                paths=None if item["closed_at"] else await self._paths(repo, number),
                created_at=item["created_at"],
                updated_at=updated,
                closed_at=item["closed_at"],
                merged_at=item["merged_at"],
            )
        return RepositoryChanges(pulls=list(pulls.values()), policy=policy)
