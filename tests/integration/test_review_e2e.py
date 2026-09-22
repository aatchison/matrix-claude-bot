"""PR review flow end to end: Synapse + fake GitHub + local bare repo, EchoRunner reviewer."""

from __future__ import annotations

from tests.gitrepo import push_new_head

from .conftest import wait_for
from .test_e2e import encrypted_room_with_bot


def review_message(h, room, root):
    return next(
        (s for s in h.admin.replies_from(h.bot_id, room, root) if s.body.startswith("**Review of")),
        None,
    )


async def start(h, gh):
    room = await encrypted_room_with_bot(h)
    root = await h.admin.send(room, f"{h.bot_id} review acme/widgets#7", mentions=[h.bot_id])
    review = await wait_for(lambda: review_message(h, room, root), what="review message")
    return room, root, review


async def test_review_then_confirm_posts_comment(review_harness):
    h, gh = review_harness
    room, root, review = await start(h, gh)
    assert "- `app.py:6` — echo: last changed line" in review.body
    assert review.body.rstrip().endswith("https://github.com/acme/widgets/pull/7/files")
    assert gh.fake.reviews == []

    await h.admin.send(room, "!confirm", thread_root=root)
    await wait_for(lambda: gh.fake.reviews, what="review posted to GitHub")
    [posted] = gh.fake.reviews
    assert posted["event"] == "COMMENT" and posted["commit_id"] == gh.head
    await wait_for(
        lambda: any(
            "Posted the review" in s.body for s in h.admin.replies_from(h.bot_id, room, root)
        ),
        what="posted confirmation",
    )


async def test_head_moved_refuses(review_harness):
    h, gh = review_harness
    room, root, _ = await start(h, gh)
    gh.fake.prs[("acme/widgets", 7)].head_sha = push_new_head(gh.remote, "acme", "widgets", 7)
    await h.admin.send(room, "!confirm", thread_root=root)
    await wait_for(
        lambda: any("new commits" in s.body for s in h.admin.replies_from(h.bot_id, room, root)),
        what="stale refusal",
    )
    assert gh.fake.reviews == []


async def test_non_superuser_confirm_ignored(review_harness):
    h, gh = review_harness
    room = await h.admin.create_encrypted_room(invite=[h.bot_id, h.carol.user_id])
    await h.admin.wait_member(room, h.bot_id)
    await wait_for(lambda: room in h.carol.invites, what="carol's invite")
    await h.carol.client.join(room)
    await h.admin.wait_member(room, h.carol.user_id)
    await h.carol.wait_member(room, h.bot_id)

    root = await h.carol.send(room, f"{h.bot_id} review acme/widgets#7", mentions=[h.bot_id])
    await wait_for(lambda: review_message(h, room, root), what="review message")
    await h.carol.send(room, "!confirm", thread_root=root)
    probe = await h.admin.send(room, "ping", mentions=[h.bot_id])
    await h.reply(h.admin, room, probe)
    assert gh.fake.reviews == []


async def test_uninstalled_repo(review_harness):
    h, gh = review_harness
    gh.fake.installed.clear()
    room = await encrypted_room_with_bot(h)
    root = await h.admin.send(room, f"{h.bot_id} review acme/widgets#7", mentions=[h.bot_id])
    reply = await h.reply(h.admin, room, root)
    assert "don't have access to acme/widgets" in reply.body
