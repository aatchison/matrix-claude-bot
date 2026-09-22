"""End-to-end behavior in encrypted rooms on a real Synapse, with EchoRunner as the agent."""

from __future__ import annotations

from nio import RoomGetStateEventResponse

from matrix_claude_bot.state import thread_key

from .conftest import Harness, wait_for


async def encrypted_room_with_bot(h: Harness) -> str:
    room = await h.admin.create_encrypted_room(invite=[h.bot_id])
    await h.admin.wait_member(room, h.bot_id)
    return room


async def test_invite_mention_threaded_reply_and_resume(harness: Harness):
    h = harness
    room = await encrypted_room_with_bot(h)
    assert h.state.is_allowed("room", room)

    root = await h.admin.send(room, "hello bot", mentions=[h.bot_id])
    first = await h.reply(h.admin, room, root)
    assert first.body == f"echo: [{h.admin.user_id}] hello bot"

    await h.admin.send(room, "second", thread_root=root, mentions=[h.bot_id])
    second = await h.reply(h.admin, room, root, count=2)
    assert second.body == f"echo: [{h.admin.user_id}] second"
    assert h.state.get_session(thread_key(room, root)).startswith("echo-")


async def test_unmentioned_message_ignored(harness: Harness):
    h = harness
    room = await encrypted_room_with_bot(h)
    await h.admin.send(room, "just talking")
    probe = await h.admin.send(room, "ping", mentions=[h.bot_id])
    await h.reply(h.admin, room, probe)
    assert [s.thread_root for s in h.admin.replies_from(h.bot_id, room)] == [probe]


async def test_admin_commands_and_allowlist(harness: Harness):
    h = harness
    room = await encrypted_room_with_bot(h)
    cmd = await h.admin.send(room, f"!allow user {h.carol.user_id}")
    reply = await h.reply(h.admin, room, cmd)
    assert f"Allowed user {h.carol.user_id}" in reply.body

    listing = await h.admin.send(room, "!allowlist")
    reply = await h.reply(h.admin, room, listing)
    assert h.carol.user_id in reply.body and room in reply.body


async def _membership(h: Harness, room: str) -> str | None:
    resp = await h.carol.client.room_get_state_event(room, "m.room.member", h.bot_id)
    if isinstance(resp, RoomGetStateEventResponse):
        return resp.content.get("membership")
    return None


async def test_invites_from_unallowed_user_rejected_until_allowed(harness: Harness):
    h = harness
    blocked = await h.carol.create_encrypted_room(invite=[h.bot_id])
    membership = None
    for _ in range(50):
        membership = await _membership(h, blocked)
        if membership == "leave":
            break
        await wait_for(lambda: True)
    assert membership == "leave"

    admin_room = await encrypted_room_with_bot(h)
    cmd = await h.admin.send(admin_room, f"!allow user {h.carol.user_id}")
    await h.reply(h.admin, admin_room, cmd)

    welcome = await h.carol.create_encrypted_room(invite=[h.bot_id])
    await h.carol.wait_member(welcome, h.bot_id)
    root = await h.carol.send(welcome, "hi", mentions=[h.bot_id])
    reply = await h.reply(h.carol, welcome, root)
    assert reply.body == f"echo: [{h.carol.user_id}] hi"


async def test_non_superuser_commands_ignored(harness: Harness):
    h = harness
    room = await h.admin.create_encrypted_room(invite=[h.bot_id, h.carol.user_id])
    await h.admin.wait_member(room, h.bot_id)
    await wait_for(lambda: room in h.carol.invites, what="carol's invite")
    await h.carol.client.join(room)
    await h.admin.wait_member(room, h.carol.user_id)
    await h.carol.wait_member(room, h.bot_id)
    await h.carol.send(room, f"!allow user {h.carol.user_id}")
    probe = await h.admin.send(room, "ping", mentions=[h.bot_id])
    await h.reply(h.admin, room, probe)
    assert not h.state.is_allowed("user", h.carol.user_id)


async def test_join_follow_and_leave(harness: Harness):
    h = harness
    room = await encrypted_room_with_bot(h)
    root = await h.admin.send(room, "what should we name the project?")
    await h.admin.send(room, "maybe talos", thread_root=root)

    await h.admin.send(room, f"{h.bot_id} join", thread_root=root)
    await h.reply(h.admin, room, root)
    assert h.state.is_followed(thread_key(room, root))

    await h.admin.send(room, "unmentioned follow-up", thread_root=root)
    followed = await h.reply(h.admin, room, root, count=2)
    assert followed.body == f"echo: [{h.admin.user_id}] unmentioned follow-up"

    await h.admin.send(room, "shh", thread_root=root)
    await h.admin.send(room, f"{h.bot_id} leave", thread_root=root)
    left = await h.reply(h.admin, room, root, count=3)
    assert "stopped following" in left.body
    assert not h.state.is_followed(thread_key(room, root))


async def test_proposal_needs_encrypted_confirm_not_reaction(harness: Harness):
    h = harness
    room = await encrypted_room_with_bot(h)
    dave = "@dave:localhost"
    root = await h.admin.send(room, f"please propose allow user {dave}", mentions=[h.bot_id])
    proposal = await wait_for(
        lambda: next(
            (
                s
                for s in h.admin.replies_from(h.bot_id, room, root)
                if s.body.startswith("Proposed:")
            ),
            None,
        ),
        what="proposal message",
    )

    # Clients send reactions unencrypted, so a ✅ carries no device proof and must not apply.
    await h.admin.react(room, proposal.event_id, "✅")
    probe = await h.admin.send(room, "ping", mentions=[h.bot_id])
    await h.reply(h.admin, room, probe)
    assert not h.state.is_allowed("user", dave)

    await h.admin.send(room, "!confirm", thread_root=root)
    await wait_for(lambda: h.state.is_allowed("user", dave), what="proposal applied")


async def test_mention_mid_thread_sees_earlier_discussion(harness: Harness):
    h = harness
    room = await encrypted_room_with_bot(h)
    root = await h.admin.send(room, "docker-compose or kubernetes?")
    await h.admin.send(room, "compose is fine", thread_root=root)
    await h.admin.send(room, "kubernetes is better", thread_root=root)
    await h.admin.send(room, "what's the difference?", thread_root=root, mentions=[h.bot_id])
    reply = await h.reply(h.admin, room, root)
    assert reply.body.startswith(f"echo: [{h.admin.user_id}] what's the difference?")
    assert reply.body.endswith("(context: 3 earlier messages)")

    await h.admin.send(room, "one more thing", thread_root=root)
    await h.admin.send(room, "and again?", thread_root=root, mentions=[h.bot_id])
    second = await h.reply(h.admin, room, root, count=2)
    assert second.body.endswith("(context: 1 earlier messages)")
