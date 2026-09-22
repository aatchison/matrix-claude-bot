from nio import InviteMemberEvent, MatrixRoom, ReactionEvent, RoomMessageText

from matrix_claude_bot.matrix_client import (
    chunk_text,
    render_reply,
    to_invite,
    to_message,
    to_reaction,
)

BOT = "@bot:x"


def room(members=3):
    r = MatrixRoom("!r:x", BOT)
    for i in range(members):
        r.add_member(f"@u{i}:x", None, None)
    return r


def text_event(content, sender="@alice:x", event_id="$e"):
    return RoomMessageText.from_dict(
        {
            "type": "m.room.message",
            "event_id": event_id,
            "sender": sender,
            "origin_server_ts": 1,
            "content": {"msgtype": "m.text", **content},
        }
    )


def test_plain_message():
    m = to_message(room(), text_event({"body": "hi"}))
    assert (m.room_id, m.event_id, m.sender, m.body, m.thread_root) == (
        "!r:x",
        "$e",
        "@alice:x",
        "hi",
        None,
    )
    assert m.encrypted is False and m.verified is False and m.is_dm is False


def test_threaded_message_with_mentions():
    ev = text_event(
        {
            "body": "yo",
            "m.mentions": {"user_ids": [BOT]},
            "m.relates_to": {"rel_type": "m.thread", "event_id": "$root"},
        }
    )
    m = to_message(room(), ev)
    assert m.thread_root == "$root"
    assert m.mentions == (BOT,)


def test_edits_are_skipped():
    ev = text_event(
        {"body": "* fixed", "m.relates_to": {"rel_type": "m.replace", "event_id": "$o"}}
    )
    assert to_message(room(), ev) is None


def test_reply_fallback_stripped():
    ev = text_event({"body": "> <@bot:x> earlier answer\n> more\n\nactual question"})
    assert to_message(room(), ev).body == "actual question"


def test_dm_detection():
    assert to_message(room(members=2), text_event({"body": "hi"})).is_dm is True


def test_encrypted_flags():
    ev = text_event({"body": "hi"})
    ev.decrypted = True
    ev.verified = True
    m = to_message(room(), ev)
    assert m.encrypted and m.verified
    ev.decrypted = False
    assert to_message(room(), ev).verified is False


def test_reaction():
    ev = ReactionEvent.from_dict(
        {
            "type": "m.reaction",
            "event_id": "$r",
            "sender": "@admin:x",
            "origin_server_ts": 1,
            "content": {
                "m.relates_to": {"rel_type": "m.annotation", "event_id": "$p", "key": "✅"}
            },
        }
    )
    r = to_reaction(room(), ev)
    assert (r.relates_to, r.key, r.sender) == ("$p", "✅", "@admin:x")


def invite_event(state_key):
    return InviteMemberEvent.from_dict(
        {
            "type": "m.room.member",
            "sender": "@admin:x",
            "state_key": state_key,
            "content": {"membership": "invite"},
        }
    )


def test_invite_only_for_bot():
    assert to_invite(room(), invite_event(BOT), BOT).inviter == "@admin:x"
    assert to_invite(room(), invite_event("@other:x"), BOT) is None


def test_render_reply_is_threaded_markdown():
    content = render_reply("**bold**", "$root")
    assert content["m.relates_to"]["rel_type"] == "m.thread"
    assert content["m.relates_to"]["event_id"] == "$root"
    assert content["m.relates_to"]["m.in_reply_to"] == {"event_id": "$root"}
    assert "<strong>bold</strong>" in content["formatted_body"]


def test_chunk_text():
    assert chunk_text("short", 10) == ["short"]
    parts = chunk_text("aaaa\nbbbb\ncccc", 10)
    assert parts == ["aaaa\nbbbb", "cccc"]
    assert chunk_text("x" * 25, 10) == ["x" * 10, "x" * 10, "x" * 5]
