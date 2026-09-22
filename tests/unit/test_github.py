import jwt
import pytest
from aiohttp.test_utils import TestServer

from matrix_claude_bot.github import (
    TOKEN_PERMISSIONS,
    GitHubClient,
    LineComment,
    NoAccess,
    NotFound,
    app_jwt,
)
from tests.fakegithub import FakeGitHub, FakePR, generate_key

PRIVATE, PUBLIC = generate_key()


@pytest.fixture
async def fake():
    gh = FakeGitHub(app_id=42, public_key_pem=PUBLIC, installed={"acme/widgets"})
    gh.prs[("acme/widgets", 7)] = FakePR(7, "a" * 40, "diff --git a/x b/x\n")
    server = TestServer(gh.app())
    await server.start_server()
    gh.base_url = str(server.make_url("")).rstrip("/")
    yield gh
    await server.close()


@pytest.fixture
async def client(fake):
    c = GitHubClient(42, PRIVATE, fake.base_url)
    yield c
    await c.close()


def test_app_jwt_claims():
    token = app_jwt(42, PRIVATE, now=1_000_000)
    claims = jwt.decode(token, PUBLIC, algorithms=["RS256"], options={"verify_exp": False})
    assert claims == {"iat": 999_940, "exp": 1_000_540, "iss": "42"}


async def test_installation_token_scoped_and_cached(client, fake):
    t1 = await client.installation_token("acme", "widgets")
    t2 = await client.installation_token("acme", "widgets")
    assert t1 == t2
    assert fake.token_requests == [{"repositories": ["widgets"], "permissions": TOKEN_PERMISSIONS}]


async def test_token_refreshed_near_expiry(client, fake):
    from datetime import UTC, datetime, timedelta

    soon = datetime.now(UTC) + timedelta(seconds=120)  # inside the 5-minute refresh margin
    fake.token_expiry = soon.strftime("%Y-%m-%dT%H:%M:%SZ")
    await client.installation_token("acme", "widgets")
    await client.installation_token("acme", "widgets")
    assert len(fake.token_requests) == 2


async def test_not_installed_is_no_access(client):
    with pytest.raises(NoAccess):
        await client.installation_token("acme", "secret")


async def test_get_pr_and_diff(client):
    pr = await client.get_pr("acme", "widgets", 7)
    assert pr.head_sha == "a" * 40
    assert pr.files_url == "https://github.com/acme/widgets/pull/7/files"
    assert pr.state == "open" and not pr.merged
    assert await client.get_diff("acme", "widgets", 7) == "diff --git a/x b/x\n"


async def test_missing_pr(client):
    with pytest.raises(NotFound):
        await client.get_pr("acme", "widgets", 999)


async def test_review_is_always_comment(client, fake):
    url = await client.create_comment_review(
        "acme",
        "widgets",
        7,
        commit_id="a" * 40,
        body="summary",
        comments=[LineComment("x", 3, "nit")],
    )
    assert url.endswith("#pullrequestreview-1")
    [posted] = fake.reviews
    assert posted["event"] == "COMMENT"
    assert posted["commit_id"] == "a" * 40
    assert posted["comments"] == [{"path": "x", "line": 3, "side": "RIGHT", "body": "nit"}]


def test_client_has_no_way_to_approve():
    import inspect

    params = inspect.signature(GitHubClient.create_comment_review).parameters
    assert "event" not in params
    assert not any("approve" in name for name in dir(GitHubClient))


async def test_non_json_error_body(fake):
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from matrix_claude_bot.github import GitHubError

    async def bad_gateway(request):
        return web.Response(status=502, text="<html>")

    app = web.Application()
    app.router.add_get("/repos/{o}/{r}/installation", bad_gateway)
    server = TestServer(app)
    await server.start_server()
    c = GitHubClient(42, PRIVATE, str(server.make_url("")).rstrip("/"))
    try:
        with pytest.raises(GitHubError) as err:
            await c.installation_token("acme", "widgets")
        assert err.value.status == 502
    finally:
        await c.close()
        await server.close()
