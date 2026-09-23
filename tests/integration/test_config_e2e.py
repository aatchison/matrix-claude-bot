"""M3 behavior end to end on Synapse: model/profile commands and the matrix tools."""

from __future__ import annotations

from matrix_claude_bot.state import thread_key

from .conftest import Harness, wait_for
from .test_e2e import encrypted_room_with_bot


async def test_model_list_and_switch(config_harness: Harness):
    h = config_harness
    room = await encrypted_room_with_bot(h)
    root = await h.admin.send(room, f"{h.bot_id} model", mentions=[h.bot_id])
    listing = await h.reply(h.admin, room, root)
    assert "`opus`: claude-opus-5-5 ← current" in listing.body
    await h.admin.send(room, f"{h.bot_id} model sonnet", thread_root=root, mentions=[h.bot_id])
    switched = await h.reply(h.admin, room, root, count=2)
    assert "Switched this thread to `sonnet`" in switched.body
    assert h.state.thread_model(thread_key(room, root)) == "sonnet"


async def test_profile_needs_trusted_superuser(config_harness: Harness):
    h = config_harness
    room = await h.admin.create_encrypted_room(invite=[h.bot_id, h.carol.user_id])
    await h.admin.wait_member(room, h.bot_id)
    await wait_for(lambda: room in h.carol.invites, what="carol's invite")
    await h.carol.client.join(room)
    await h.carol.wait_member(room, h.bot_id)
    await h.carol.send(room, "!profile quiet")
    root = await h.admin.send(room, "!profile quiet")
    reply = await h.reply(h.admin, room, root)
    assert "now uses profile `quiet`" in reply.body
    assert h.state.room_profile(room) == "quiet"


async def test_create_thread_seeds_and_follows(config_harness: Harness):
    h = config_harness
    room = await encrypted_room_with_bot(h)
    root = await h.admin.send(
        room, "make thread: Blackboard design | Summary of our ideas", mentions=[h.bot_id]
    )
    ack = await h.reply(h.admin, room, root)
    assert "Created thread" in ack.body
    seeded = await wait_for(
        lambda: next(
            (
                s
                for s in h.admin.seen
                if s.sender == h.bot_id
                and s.room_id == room
                and s.thread_root is None
                and s.body.startswith("**Blackboard design**")
            ),
            None,
        ),
        what="seeded thread",
    )
    assert "Summary of our ideas" in seeded.body
    # the bot follows the new thread, so an unmentioned reply there gets an answer
    await h.admin.send(room, "first thought", thread_root=seeded.event_id)
    followed = await h.reply(h.admin, room, seeded.event_id)
    assert followed.body.startswith(f"echo: [{h.admin.user_id}] first thought")
