import pytest

from matrix_claude_bot.access import Access
from matrix_claude_bot.commands import CANCELLED_REVIEW, NO_THREAD_PROPOSALS
from matrix_claude_bot.config import Config
from matrix_claude_bot.events import (
    Invite,
    JoinRoom,
    Message,
    PublishReview,
    RejectInvite,
    Reply,
    RunAgent,
    RunReview,
)
from matrix_claude_bot.router import (
    LEFT_THREAD,
    NEED_ENCRYPTION,
    NEED_VERIFIED,
    REVIEW_USAGE,
    REVIEWS_OFF,
    Router,
)
from matrix_claude_bot.state import Proposal, State, thread_key

BOT = "@bot:x"
SU = "@admin:x"
ROOM = "!room:x"
CFG = Config(homeserver="http://hs", bot_user_id=BOT, bot_display_name="Talos", superuser=SU)

_ids = iter(range(1_000_000))


def msg(body, sender="@alice:x", room=ROOM, thread=None, mentions=(), enc=True, ver=False):
    return Message(room, f"$e{next(_ids)}", sender, body, thread, tuple(mentions), enc, ver)


def su_msg(body, **kw):
    return msg(body, sender=SU, ver=True, **kw)


@pytest.fixture
def state():
    return State(":memory:")


@pytest.fixture
def router(state):
    return Router(CFG, state, Access(state, SU), clock=lambda: 1000.0)


@pytest.fixture
def allowed_room(state):
    state.allow("room", ROOM)


# invites


def test_invite_from_superuser_joins_and_allows_room(router, state):
    assert router.handle(Invite(ROOM, SU)) == [JoinRoom(ROOM)]
    assert state.is_allowed("room", ROOM)


def test_invite_from_stranger_rejected(router, state):
    assert router.handle(Invite(ROOM, "@mallory:x")) == [RejectInvite(ROOM)]
    assert not state.is_allowed("room", ROOM)


def test_invite_to_allowed_room_joins_without_allowing_inviter(router, state, allowed_room):
    assert router.handle(Invite(ROOM, "@carol:x")) == [JoinRoom(ROOM)]
    assert not state.is_allowed("user", "@carol:x")


def test_invite_from_allowed_user_allows_room(router, state):
    state.allow("user", "@bob:x")
    assert router.handle(Invite("!new:x", "@bob:x")) == [JoinRoom("!new:x")]
    assert state.is_allowed("room", "!new:x")


# dedupe and self


def test_own_messages_ignored(router, allowed_room):
    assert router.handle(msg("@bot:x hi", sender=BOT)) == []


def test_duplicate_event_ignored(router, allowed_room):
    ev = msg("Talos hi")
    assert router.handle(ev)
    assert router.handle(ev) == []


# commands


def test_superuser_command_runs(router, state):
    [reply] = router.handle(su_msg("!allow user @bob:x"))
    assert isinstance(reply, Reply) and "Allowed user @bob:x" in reply.text
    assert state.is_allowed("user", "@bob:x")


def test_command_reply_goes_to_thread(router):
    [reply] = router.handle(su_msg("!allowlist", thread="$root"))
    assert reply.thread_root == "$root"


def test_non_superuser_command_ignored_even_in_allowed_room(router, state, allowed_room):
    assert router.handle(msg("!allow user @mallory:x", ver=True)) == []
    assert not state.is_allowed("user", "@mallory:x")


def test_superuser_unverified_device_refused(router, state):
    [reply] = router.handle(msg("!allow user @bob:x", sender=SU, ver=False))
    assert reply.text == NEED_VERIFIED
    assert not state.is_allowed("user", "@bob:x")


def test_superuser_unencrypted_room_refused(router, state):
    [reply] = router.handle(msg("!allow user @bob:x", sender=SU, enc=False, ver=True))
    assert reply.text == NEED_ENCRYPTION
    assert not state.is_allowed("user", "@bob:x")


def test_malformed_command_gets_usage(router):
    [reply] = router.handle(su_msg("!allow nonsense"))
    assert reply.text.startswith("Usage")


def test_commands_never_reach_agent(router, allowed_room):
    actions = router.handle(msg("!hello Talos", mentions=(BOT,)))
    assert not any(isinstance(a, RunAgent) for a in actions)


# room gate and triggers


def test_unallowed_room_ignored(router):
    assert router.handle(msg("Talos hi", mentions=(BOT,))) == []


def test_allowed_user_can_use_any_room(router, state):
    state.allow("user", "@bob:x")
    [action] = router.handle(msg("Talos hi", sender="@bob:x", room="!elsewhere:x"))
    assert isinstance(action, RunAgent)


def test_unmentioned_message_ignored(router, allowed_room):
    assert router.handle(msg("just chatting")) == []


@pytest.mark.parametrize(
    ("body", "mentions"),
    [
        ("hey", (BOT,)),
        ("@bot:x what's up", ()),
        ("talos: what's up", ()),
        ("what do you think, Talos?", ()),
    ],
)
def test_mention_triggers_agent(router, allowed_room, body, mentions):
    ev = msg(body, mentions=mentions)
    assert router.handle(ev) == [
        RunAgent(ROOM, ev.event_id, ev.sender, body, False, event_id=ev.event_id)
    ]


def test_name_inside_word_is_not_mention(router, allowed_room):
    assert router.handle(msg("the talosian empire")) == []


def test_direct_invite_marks_dm_and_triggers_without_mention(router, state):
    assert router.handle(Invite("!dm:x", SU, is_direct=True)) == [JoinRoom("!dm:x")]
    [action] = router.handle(msg("hello", room="!dm:x"))
    assert isinstance(action, RunAgent)


def test_two_person_room_without_direct_flag_needs_mention(router, state):
    router.handle(Invite("!pair:x", SU))
    assert router.handle(msg("hello", room="!pair:x")) == []


def test_thread_root_used_for_threaded_message(router, allowed_room):
    [action] = router.handle(msg("Talos more", thread="$root"))
    assert action.thread_root == "$root"


def test_superuser_flag_requires_trusted_event(router):
    [trusted] = router.handle(su_msg("Talos hi"))
    [untrusted] = router.handle(msg("Talos hi", sender=SU, ver=False))
    assert trusted.superuser is True
    assert untrusted.superuser is False


# join / leave / follow


def test_join_follows_thread(router, state, allowed_room):
    ev = msg("Talos: join", thread="$root")
    [action] = router.handle(ev)
    assert action == RunAgent(ROOM, "$root", ev.sender, ev.body, False, event_id=ev.event_id)
    assert state.is_followed(thread_key(ROOM, "$root"))


def test_followed_thread_triggers_without_mention(router, state, allowed_room):
    state.follow(thread_key(ROOM, "$root"))
    [action] = router.handle(msg("unmentioned", thread="$root"))
    assert isinstance(action, RunAgent)


def test_leave_unfollows(router, state, allowed_room):
    state.follow(thread_key(ROOM, "$root"))
    [reply] = router.handle(msg("@bot:x leave", thread="$root"))
    assert reply == Reply(ROOM, "$root", LEFT_THREAD)
    assert not state.is_followed(thread_key(ROOM, "$root"))
    assert router.handle(msg("unmentioned", thread="$root")) == []


def test_join_mid_sentence_is_a_normal_message(router, state, allowed_room):
    [action] = router.handle(msg("should Talos join us?", thread="$root"))
    assert isinstance(action, RunAgent)
    assert not state.is_followed(thread_key(ROOM, "$root"))


# proposals


@pytest.fixture
def proposal(state):
    p = Proposal("$prop", ROOM, "$root", "allow", "user", "@dave:x", 990.0)
    state.add_proposal(p)
    return p


def test_superuser_confirms_proposal_in_thread(router, state, proposal):
    [reply] = router.handle(su_msg("!confirm", thread="$root"))
    assert reply.thread_root == "$root"
    assert "Allowed user @dave:x" in reply.text
    assert state.is_allowed("user", "@dave:x")
    [again] = router.handle(su_msg("!confirm", thread="$root"))
    assert again.text == NO_THREAD_PROPOSALS


def test_cancel_discards_proposal(router, state, proposal):
    [reply] = router.handle(su_msg("!cancel", thread="$root"))
    assert "Cancelled" in reply.text
    assert not state.is_allowed("user", "@dave:x")
    assert state.pending_proposals(1000.0, 86400) == []


def test_confirm_only_applies_this_threads_proposals(router, state, proposal):
    [reply] = router.handle(su_msg("!confirm", thread="$elsewhere"))
    assert reply.text == NO_THREAD_PROPOSALS
    assert not state.is_allowed("user", "@dave:x")


@pytest.mark.parametrize(
    "event",
    [
        msg("!confirm", sender="@mallory:x", thread="$root", ver=True),
        msg("!confirm", sender=SU, thread="$root", ver=False),
        msg("!confirm", sender=SU, thread="$root", enc=False, ver=True),
    ],
)
def test_untrusted_confirm_ignored(router, state, proposal, event):
    router.handle(event)
    assert not state.is_allowed("user", "@dave:x")


def test_expired_proposal_not_confirmable(state):
    state.add_proposal(Proposal("$prop", ROOM, "$root", "allow", "user", "@dave:x", 0.0))
    r = Router(CFG, state, Access(state, SU), clock=lambda: 1e9)
    [reply] = r.handle(su_msg("!confirm", thread="$root"))
    assert reply.text == NO_THREAD_PROPOSALS
    assert not state.is_allowed("user", "@dave:x")


# reviews

GH_CFG = Config(
    homeserver="http://hs",
    bot_user_id=BOT,
    bot_display_name="Talos",
    superuser=SU,
    github_app_id=42,
)


@pytest.fixture
def gh_router(state):
    return Router(GH_CFG, state, Access(state, SU), clock=lambda: 1000.0)


@pytest.mark.parametrize(
    "body",
    [
        "Talos review acme/widgets#7",
        "@bot:x: review https://github.com/acme/widgets/pull/7",
        "talos, Review acme/widgets#7",
    ],
)
def test_review_trigger(gh_router, allowed_room, body):
    ev = msg(body)
    [action] = gh_router.handle(ev)
    assert action == RunReview(ROOM, ev.event_id, ev.sender, "acme", "widgets", 7, False)


def test_review_in_thread_uses_thread_root(gh_router, allowed_room):
    [action] = gh_router.handle(su_msg("Talos review acme/widgets#7", thread="$root"))
    assert action.thread_root == "$root" and action.superuser is True


def test_review_bad_ref_gets_usage(gh_router, allowed_room):
    [reply] = gh_router.handle(msg("Talos review something"))
    assert reply.text == REVIEW_USAGE


def test_review_without_github_configured(router, allowed_room):
    [reply] = router.handle(msg("Talos review acme/widgets#7"))
    assert reply.text == REVIEWS_OFF


def test_review_needs_room_access(gh_router):
    assert gh_router.handle(msg("Talos review acme/widgets#7")) == []


def test_review_word_mid_sentence_is_normal_message(gh_router, allowed_room):
    [action] = gh_router.handle(msg("can Talos review acme/widgets#7?"))
    assert isinstance(action, RunAgent)


@pytest.fixture
def pending_review(state):
    key = thread_key(ROOM, "$root")
    state.start_review(key, ROOM, "$root", "acme", "widgets", 7, "a" * 40, "/w/pr-7")
    state.set_draft(key, '{"summary": "s", "comments": []}', now=990.0)
    return key


def test_confirm_publishes_pending_review(gh_router, pending_review):
    assert gh_router.handle(su_msg("!confirm", thread="$root")) == [PublishReview(ROOM, "$root")]


def test_confirm_publishes_review_and_applies_proposals(gh_router, state, pending_review):
    state.add_proposal(Proposal("$p", ROOM, "$root", "allow", "user", "@dave:x", 995.0))
    actions = gh_router.handle(su_msg("!confirm", thread="$root"))
    assert "Allowed user @dave:x" in actions[0].text
    assert actions[1] == PublishReview(ROOM, "$root")


def test_confirm_with_expired_draft_does_not_publish(state, pending_review):
    r = Router(GH_CFG, state, Access(state, SU), clock=lambda: 1e9)
    [reply] = r.handle(su_msg("!confirm", thread="$root"))
    assert reply.text == NO_THREAD_PROPOSALS


@pytest.mark.parametrize(
    "event",
    [
        msg("!confirm", sender="@mallory:x", thread="$root", ver=True),
        msg("!confirm", sender=SU, thread="$root", ver=False),
        msg("!confirm", sender=SU, thread="$root", enc=False, ver=True),
    ],
)
def test_untrusted_confirm_never_publishes(gh_router, pending_review, event):
    assert not any(isinstance(a, PublishReview) for a in gh_router.handle(event))


def test_cancel_clears_draft(gh_router, state, pending_review):
    [reply] = gh_router.handle(su_msg("!cancel", thread="$root"))
    assert reply.text == CANCELLED_REVIEW
    assert state.pending_draft(pending_review, 1000.0, 86400) is None
    assert state.is_review_thread(pending_review)


def test_reply_to_is_passed_through(router, allowed_room):
    ev = Message(ROOM, "$e-reply", "@alice:x", "Talos: this?", "$root", (), True, False, "$q")
    [action] = router.handle(ev)
    assert action.reply_to == "$q" and action.event_id == "$e-reply"
