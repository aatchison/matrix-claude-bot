"""A small fake of the GitHub REST endpoints the bot uses."""

from __future__ import annotations

import secrets
from dataclasses import dataclass, field
from typing import Any

import jwt
from aiohttp import web


@dataclass
class FakePR:
    number: int
    head_sha: str
    diff: str
    title: str = "Add a feature"
    body: str = "Please review."
    author: str = "contributor"
    state: str = "open"
    merged: bool = False
    head_ref: str = "feature"
    base_ref: str = "main"


@dataclass
class FakeGitHub:
    app_id: int
    public_key_pem: str
    installed: set[str] = field(default_factory=set)  # "owner/repo"
    prs: dict[tuple[str, int], FakePR] = field(default_factory=dict)
    reviews: list[dict[str, Any]] = field(default_factory=list)
    token_requests: list[dict[str, Any]] = field(default_factory=list)
    tokens: dict[str, str] = field(default_factory=dict)  # token -> "owner/repo"
    token_expiry: str = "2099-01-01T00:00:00Z"
    base_url: str = ""

    def _app_auth(self, request: web.Request) -> None:
        auth = request.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            raise web.HTTPUnauthorized()
        claims = jwt.decode(auth[7:], self.public_key_pem, algorithms=["RS256"])
        if claims["iss"] != str(self.app_id):
            raise web.HTTPUnauthorized()

    def _repo_auth(self, request: web.Request, full: str) -> None:
        auth = request.headers.get("Authorization", "")
        if self.tokens.get(auth.removeprefix("Bearer ")) != full:
            raise web.HTTPUnauthorized()

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/repos/{owner}/{repo}/installation", self.installation)
        app.router.add_post("/app/installations/{iid}/access_tokens", self.access_token)
        app.router.add_get("/repos/{owner}/{repo}/pulls/{n}", self.pull)
        app.router.add_post("/repos/{owner}/{repo}/pulls/{n}/reviews", self.review)
        return app

    async def installation(self, request: web.Request) -> web.Response:
        self._app_auth(request)
        full = f"{request.match_info['owner']}/{request.match_info['repo']}"
        if full not in self.installed:
            return web.json_response({"message": "Not Found"}, status=404)
        return web.json_response({"id": abs(hash(full)) % 10**6})

    async def access_token(self, request: web.Request) -> web.Response:
        self._app_auth(request)
        body = await request.json()
        self.token_requests.append(body)
        full = next(f for f in self.installed if f.split("/")[1] == body["repositories"][0])
        token = f"ghs_{secrets.token_hex(8)}"
        self.tokens[token] = full
        return web.json_response({"token": token, "expires_at": self.token_expiry}, status=201)

    def _pr(self, request: web.Request) -> tuple[str, FakePR]:
        full = f"{request.match_info['owner']}/{request.match_info['repo']}"
        self._repo_auth(request, full)
        pr = self.prs.get((full, int(request.match_info["n"])))
        if pr is None:
            raise web.HTTPNotFound(text='{"message": "Not Found"}')
        return full, pr

    async def pull(self, request: web.Request) -> web.Response:
        full, pr = self._pr(request)
        if request.headers.get("Accept") == "application/vnd.github.diff":
            return web.Response(text=pr.diff)
        return web.json_response(
            {
                "number": pr.number,
                "title": pr.title,
                "body": pr.body,
                "user": {"login": pr.author},
                "state": pr.state,
                "merged": pr.merged,
                "head": {"sha": pr.head_sha, "ref": pr.head_ref},
                "base": {"ref": pr.base_ref},
                "html_url": f"https://github.com/{full}/pull/{pr.number}",
            }
        )

    async def review(self, request: web.Request) -> web.Response:
        full, pr = self._pr(request)
        body = await request.json()
        self.reviews.append({"repo": full, "number": pr.number, **body})
        url = f"https://github.com/{full}/pull/{pr.number}#pullrequestreview-{len(self.reviews)}"
        return web.json_response({"id": len(self.reviews), "html_url": url})


def generate_key() -> tuple[str, str]:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    public = (
        key.public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        .decode()
    )
    return private, public
