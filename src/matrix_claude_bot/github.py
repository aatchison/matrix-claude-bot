"""GitHub App client. Runs in the daemon only; Claude never sees these tokens."""

from __future__ import annotations

import json as json_lib
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import aiohttp
import jwt

API_VERSION = "2022-11-28"
TOKEN_PERMISSIONS = {"pull_requests": "write", "contents": "read", "metadata": "read"}
TOKEN_REFRESH_MARGIN_S = 300
REQUEST_TIMEOUT_S = 30


class GitHubError(RuntimeError):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"GitHub {status}: {message}")
        self.status = status
        self.message = message


class NoAccess(GitHubError):
    """The App isn't installed on the repo (or the repo doesn't exist)."""


class NotFound(GitHubError):
    pass


@dataclass(frozen=True)
class PullRequest:
    number: int
    title: str
    body: str
    author: str
    state: str
    merged: bool
    head_sha: str
    head_ref: str
    base_ref: str
    html_url: str

    @property
    def files_url(self) -> str:
        return f"{self.html_url}/files"


@dataclass(frozen=True)
class LineComment:
    path: str
    line: int
    body: str


def app_jwt(app_id: int, private_key_pem: str, now: float) -> str:
    claims = {"iat": int(now) - 60, "exp": int(now) + 540, "iss": str(app_id)}
    return jwt.encode(claims, private_key_pem, algorithm="RS256")


def _parse_expiry(value: str) -> float:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


class GitHubClient:
    def __init__(
        self,
        app_id: int,
        private_key_pem: str,
        api_base: str = "https://api.github.com",
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._app_id = app_id
        self._key = private_key_pem
        self._api = api_base.rstrip("/")
        self._clock = clock
        self._tokens: dict[tuple[str, str], tuple[str, float]] = {}
        self._session: aiohttp.ClientSession | None = None

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    def _http(self) -> aiohttp.ClientSession:
        if self._session is None:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_S)
            )
        return self._session

    async def _request(
        self,
        method: str,
        path: str,
        auth: str,
        *,
        json: dict[str, Any] | None = None,
        accept: str = "application/vnd.github+json",
    ) -> tuple[int, Any]:
        headers = {
            "Authorization": f"Bearer {auth}",
            "Accept": accept,
            "X-GitHub-Api-Version": API_VERSION,
            "User-Agent": "matrix-claude-bot",
        }
        async with self._http().request(
            method, f"{self._api}{path}", headers=headers, json=json
        ) as resp:
            text = await resp.text()
            if accept != "application/vnd.github+json":
                return resp.status, text
            try:
                return resp.status, json_lib.loads(text) if text else {}
            except ValueError:
                return resp.status, {"message": text[:200]}

    @staticmethod
    def _error(status: int, data: Any) -> GitHubError:
        message = data.get("message", "") if isinstance(data, dict) else str(data)[:200]
        if status == 404:
            return NotFound(status, message)
        return GitHubError(status, message)

    async def installation_token(self, owner: str, repo: str) -> str:
        key = (owner.lower(), repo.lower())
        cached = self._tokens.get(key)
        now = self._clock()
        if cached and cached[1] - TOKEN_REFRESH_MARGIN_S > now:
            return cached[0]
        app_token = app_jwt(self._app_id, self._key, now)
        status, data = await self._request("GET", f"/repos/{owner}/{repo}/installation", app_token)
        if status == 404:
            raise NoAccess(status, f"App is not installed on {owner}/{repo}")
        if status != 200:
            raise self._error(status, data)
        status, data = await self._request(
            "POST",
            f"/app/installations/{data['id']}/access_tokens",
            app_token,
            json={"repositories": [repo], "permissions": TOKEN_PERMISSIONS},
        )
        if status != 201:
            raise self._error(status, data)
        token = data["token"]
        self._tokens[key] = (token, _parse_expiry(data["expires_at"]))
        return token

    async def get_pr(self, owner: str, repo: str, number: int) -> PullRequest:
        token = await self.installation_token(owner, repo)
        status, data = await self._request("GET", f"/repos/{owner}/{repo}/pulls/{number}", token)
        if status != 200:
            raise self._error(status, data)
        return PullRequest(
            number=data["number"],
            title=data.get("title") or "",
            body=data.get("body") or "",
            author=(data.get("user") or {}).get("login", ""),
            state=data["state"],
            merged=bool(data.get("merged")),
            head_sha=data["head"]["sha"],
            head_ref=data["head"].get("ref", ""),
            base_ref=data["base"].get("ref", ""),
            html_url=data["html_url"],
        )

    async def get_diff(self, owner: str, repo: str, number: int) -> str:
        token = await self.installation_token(owner, repo)
        status, data = await self._request(
            "GET",
            f"/repos/{owner}/{repo}/pulls/{number}",
            token,
            accept="application/vnd.github.diff",
        )
        if status != 200:
            raise self._error(status, data)
        return data

    async def create_comment_review(
        self,
        owner: str,
        repo: str,
        number: int,
        *,
        commit_id: str,
        body: str,
        comments: list[LineComment],
    ) -> str:
        """Post a COMMENT review. There is deliberately no way to choose another event."""
        token = await self.installation_token(owner, repo)
        payload = {
            "commit_id": commit_id,
            "body": body,
            "event": "COMMENT",
            "comments": [
                {"path": c.path, "line": c.line, "side": "RIGHT", "body": c.body} for c in comments
            ],
        }
        status, data = await self._request(
            "POST", f"/repos/{owner}/{repo}/pulls/{number}/reviews", token, json=payload
        )
        if status != 200:
            raise self._error(status, data)
        return data.get("html_url", "")
