# matrix-claude-bot — Milestone 1 design: basic Matrix functionality

Date: 2026-09-22
Status: draft, pending review

## Goal

A long-lived Matrix bot backed by Claude Code, running in a container. It
joins rooms when invited, replies in threads when mentioned, remembers
context per thread, and can be asked to join and follow an existing thread.
One superuser manages who can use it.

Milestone 1 covers Matrix behavior and access control only. GitHub code
review is milestone 2 and is out of scope here, except where this design
has to leave room for it.

Milestone 1 runs against a **local dev Synapse** under Docker Compose on
work-dev-2. Pointing it at the real (E2EE) homeserver comes after M1 works
locally. Hosting beyond work-dev-2 is deferred.

## Decisions

| Topic | Decision |
|---|---|
| Matrix library | `matrix-nio[e2e]` daemon (single process owns sync, E2EE store, and all sends) |
| matrix-commander | Used for setup only: login (creates device + credentials), emoji device verification, manual debugging. Never runs concurrently with the daemon against the same store. |
| Claude | Claude Code via the Python Agent SDK (`claude-agent-sdk`), inside the bot container |
| Encryption | E2EE rooms must work (production homeserver uses them); the dev Synapse test room is encrypted too |
| Access | One config-defined superuser; allowlist of users and rooms managed from chat |
| Repo | `aatchison/matrix-claude-bot`, private |
| Deployment (M1) | Docker + Docker Compose, locally on work-dev-2 |

Rejected alternatives:

- **Wrapping matrix-commander as a subprocess** (`--listen forever --output
  json` plus a new `matrix-commander -m` process per reply). The listener
  and each sender would share one device and one E2EE store. Writing to
  that from several processes at once corrupts olm/megolm state and
  produces messages recipients can't decrypt. Every send also pays the
  client startup cost.
- **maubot plugin.** A separate server with its own admin UI and plugin
  packaging, which is more than one bot needs. Hosting a Claude Code agent
  inside a plugin is awkward.

## Access control

**Superuser.** Exactly one Matrix user ID, set with `SUPERUSER` in the
environment. It cannot be changed from chat.

**Trusted superuser event.** An event where the sender equals `SUPERUSER`
**and** it was sent from a device the bot has verified. Only trusted
superuser events can change the allowlist. matrix-nio has no cross-signing
support, so each superuser device must be verified with the bot directly
(emoji SAS) during setup. A superuser admin command from an unverified
device gets the reply "Admin commands need a verified device" and changes
nothing. In unencrypted rooms there is no device proof, so admin commands
are accepted only from encrypted rooms or DMs.

**Allowlist** (persisted in SQLite):

- *Allowed room*: the bot joins on invite, and any member can @mention it.
- *Allowed user*: may invite the bot to any room (that room is then
  auto-allowed), DM it, and mention it in any room the bot is in.
- Everything else is ignored silently. Invites are rejected, and mentions
  from outside allowed rooms/users get no reply.

The superuser is always implicitly an allowed user.

**Admin commands** are handled by the daemon, never by Claude:

```
!allow user <@user:server>
!allow room <!roomid:server | here>
!deny user <@user:server>
!deny room <!roomid:server | here>
!allowlist
!proposals
!confirm      (in a proposal's thread)
!cancel       (in a proposal's thread)
```

`!`-prefixed messages from anyone except a trusted superuser are ignored
and never forwarded to Claude.

**Natural-language admin (propose-and-confirm).** In Claude sessions
started by a trusted superuser event, Claude gets a
`propose_allowlist_change(action, kind, target)` tool. The tool only
records a pending proposal. The daemon posts "Proposed: `!allow user
@bob:…`. Reply `!confirm` in this thread to apply it, or `!cancel`" and
applies it only when a trusted superuser sends `!confirm` in that thread.
Proposals expire after 24 hours. Sessions not started by the superuser
don't get the tool at all.

Confirmation is a text command, not a ✅ reaction: Element (matrix-js-sdk)
and matrix-nio send `m.reaction` events unencrypted even in E2EE rooms, so
a reaction can never carry the verified-device proof that admin changes
require. Found by the E2EE integration test (T8).

Rationale: content Claude reads (thread messages, later PR text) can
contain prompt injection. Allowlist changes always need a deterministic
check on the superuser plus a verified device, whatever Claude outputs.

## Components

One Python package (`matrix_claude_bot`), one process.

| Module | Responsibility | Depends on |
|---|---|---|
| `config.py` | Load and validate env config | — |
| `state.py` | SQLite: allowlist, thread→session map, followed threads, pending proposals, processed event IDs, sync token | sqlite3 |
| `access.py` | Pure policy: `can_invite(user, room)`, `room_allowed(room)`, `is_trusted_superuser(event)` | state |
| `commands.py` | Parse and execute `!` admin commands; format `!allowlist` output | access, state |
| `router.py` | Per event: ignore / admin command (incl. proposal confirm) / join / leave / dispatch to agent. No I/O of its own; returns actions. | access, commands, state |
| `agent.py` | Claude Agent SDK wrapper: per-thread session resume, per-thread serial queue, global concurrency limit, timeout, no-reply sentinel, `can_use_tool` path fence, proposal tool | claude-agent-sdk, state |
| `matrix_client.py` | nio `AsyncClient`: load credentials and store, sync loop, decrypt, send threaded replies (markdown→HTML), typing, fetch thread history, join/reject invites | matrix-nio |
| `main.py` | Wire it all together; graceful shutdown | all |

`router.py` is kept free of I/O so that most of the security-relevant logic
can be unit-tested with plain fake events.

## Event flow

1. **Invite.** If the inviter is the superuser or an allowed user, join and
   add the room to the allowlist. If the room is already allowed, join.
   Otherwise reject.
2. **Incoming message.** Decrypt. Drop it if it was sent by the bot, is
   already in processed event IDs, or arrived in the initial backlog sync.
   The sync token is saved after each sync, so restarts don't replay old
   messages.
3. **Admin command.** A `!` prefix from a trusted superuser runs the
   command and replies with the result. A `!` prefix from anyone else is
   dropped.
4. **Proposal confirmation.** `!confirm` / `!cancel` from a trusted
   superuser in a proposal's thread applies or discards the pending
   proposals in that thread (handled as an admin command in step 3).
5. **Room gate.** Stop unless the room is allowed, or the sender is an
   allowed user.
6. **Thread key.** A message inside a thread (`m.relates_to.rel_type ==
   m.thread`) uses the thread root event ID. For a top-level message, the
   message itself becomes the root, and the bot replies in a new thread
   under it.
7. **Trigger.** Act if any of these is true: the bot is mentioned
   (`m.mentions.user_ids`, or its user ID or display name appears in the
   body), the room is a DM with the bot, or the thread is followed. A room
   is a DM when the bot joined it from an invite with `is_direct: true`
   (what Element sends for DMs); a room merely having two members isn't
   enough.
8. **Thread context.** Before each Claude run in a thread, the bot fetches
   the thread (root plus the latest 100 messages) and puts in front of the
   prompt every message Claude hasn't seen yet. That covers everyone's
   messages, not only mentions, and skips the bot's own replies, which are
   already in the session. The state DB tracks the last event Claude saw per
   thread, so a mention partway through a discussion gets the whole thread
   and later runs get only what's new. If the triggering message is a reply
   to something outside that set, the replied-to message is included too.
   **`@bot join`** marks the thread followed, and **`@bot leave`** unfollows
   it.
9. **Dispatch.** Queue the job on the thread's queue. Show typing while it
   runs. Post Claude's reply into the thread, unless the reply is exactly
   `<no-reply/>`, in which case post nothing. Save the returned session ID
   under the thread key.

## Claude runtime

**Invocation.** `claude-agent-sdk` with a pinned Claude Code CLI version.
The first message in a thread starts a new session. Later messages resume
the session ID stored for that thread.

**Prompt shape.** Each user turn starts with the sender:
`[@alice:server] message text`. The first turn after `join` includes the
thread history in the same format.

**System prompt** tells Claude it is a bot in a multi-user Matrix room,
that replies render as Matrix markdown, that in followed threads it should
answer with exactly `<no-reply/>` when it has nothing useful to add, and
that it cannot change access itself (only propose, when the tool is
present).

**Allowed tools (M1):** `Read`, `Glob`, `Grep`, `WebFetch`, `WebSearch`,
plus `propose_allowlist_change` in superuser sessions only. `Bash`, `Edit`
and `Write` are not allowed in M1.

**Path fence.** A `can_use_tool` callback rejects any file path outside
`/work/threads/<thread-key-hash>/`. That excludes `/data` (Matrix
credentials, E2EE store, state DB) and `/home/bot/.claude`.

**Known gap, handled in M2.** The Claude credential is in the process
environment. M1 keeps it out of reach by disallowing `Bash`. M2 has to
solve this before it enables `Bash` for code review, for example with a
credential-holding proxy or a separate sandboxed agent process.

**Limits.** 2 concurrent runs globally and 1 per thread (later messages
queue). 5-minute timeout and a max-turns cap per run. Replies over the
Matrix size limit are split into several messages.

**Errors.** A failed run posts a short message in the thread (e.g.
"⚠️ run failed: timeout") and logs details to stdout. The event still
counts as processed, so it isn't retried in a loop.

## Container and deployment

- Base image: `python:3.12-slim`, with `matrix-nio[e2e]`,
  `claude-agent-sdk` (which bundles a pinned Claude Code CLI), and
  matrix-commander. matrix-nio 0.26+ uses vodozemac (Rust, prebuilt
  wheels) instead of libolm, so no C library is needed. 3.12 is kept as a
  conservative pin.
- Runs as non-root user `bot`.
- Volumes: `data` → `/data` (credentials, E2EE store, state DB),
  `claude-home` → `/home/bot/.claude` (session files, so resume survives
  restarts), `work` → `/work`.
- Config via `.env`: `HOMESERVER`, `BOT_USER_ID`, `BOT_DISPLAY_NAME`,
  `SUPERUSER`, and one of `CLAUDE_CODE_OAUTH_TOKEN` / `ANTHROPIC_API_KEY`.

**Compose services**

- `bot`: the daemon, `restart: unless-stopped`.
- `setup`: same image, run by hand: `setup login`, `setup verify`.
- `synapse` + `element` (profile `dev`): local homeserver and web client
  for development and integration tests.

**First-time setup (dev)**

1. `docker compose --profile dev up -d synapse element`; register the bot
   user and a superuser test user on the local Synapse.
2. `docker compose run --rm setup login`: writes `/data/credentials.json`
   and the E2EE store.
3. `docker compose run --rm setup verify`: emoji-verify the bot against
   each superuser device (daemon stopped).
4. `docker compose up -d bot`. As the superuser, invite the bot to an
   encrypted room and mention it.

The same steps apply later against the real homeserver, minus step 1's
Synapse (the bot account is created by hand).

**Early risk to verify first.** The plan assumes the daemon can use the
store and device that matrix-commander creates (same nio store format and
device ID). If that fails, replace `setup login` / `setup verify` with a
small nio-based helper. The setup UX stays the same.

## Testing

- **Unit tests (pytest)** for `access`, `commands`, `router` and `state`
  with fake events. Required cases: unallowed room ignored; non-superuser
  `!allow` ignored; superuser on an unverified device refused; superuser
  command in an unencrypted room refused; `!confirm` from the wrong user,
  an unverified device, or a different thread ignored; ✅ reactions never
  apply a proposal; expired proposal ignored; thread-key rules
  (in-thread vs top-level); invite accept/reject; backlog and duplicate
  events dropped.
- **Agent wrapper tests** with a fake SDK client: session create vs
  resume, per-thread serialization, global concurrency limit, timeout
  handling, `<no-reply/>` suppression, `can_use_tool` path denial, and the
  proposal tool present only in superuser sessions.
- **Integration test** (dev profile, Claude replaced by a fake agent):
  register bot + test user on the local Synapse, create an **encrypted**
  room, and cover invite/join, mention → threaded reply, follow-up resumes
  the same session, `join`/`leave` in an existing thread, and the
  `!allow`/`!deny` flow.
- **Manual smoke test:** one real Claude run against the local Synapse.

## Out of scope for M1

GitHub code review and any `Bash`/`Edit`/`Write` tool access; hosting
beyond work-dev-2; connecting to the production homeserver (comes right
after M1); cross-signing; multiple superusers; per-room tool policies;
media/attachments.
