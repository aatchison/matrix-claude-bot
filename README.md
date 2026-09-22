# matrix-claude-bot

A Matrix chatbot backed by Claude Code. It joins rooms it's allowed in,
answers @mentions in threads, remembers each thread's conversation, and can
follow an existing thread when asked. One superuser controls who may use it
by talking to it.

- Design: [docs/superpowers/specs/2026-09-22-matrix-claude-bot-design.md](docs/superpowers/specs/2026-09-22-matrix-claude-bot-design.md)
- M1 plan: [docs/superpowers/plans/2026-09-22-m1-basic-matrix.md](docs/superpowers/plans/2026-09-22-m1-basic-matrix.md)

## How it works

A single Python process runs a matrix-nio client (E2EE via vodozemac). It
turns each Matrix event into a plain dataclass, and a pure router decides
what to do: ignore it, run an admin command, follow or leave a thread, or
hand the message to Claude. Claude runs through `claude-agent-sdk` with one
session per Matrix thread, so follow-ups resume the same conversation.

State (allowlist, thread sessions, followed threads, pending proposals) is
in SQLite at `/data/state.db`. The Matrix credentials and E2EE store are in
`/data` too. Only one process may use `/data/store` at a time.

## Using the bot

- **Mention it** (`@bot:server …`, or its display name) in an allowed room.
  It replies in a thread under your message.
- **Keep talking in that thread.** Mention it again and it continues the
  same Claude session.
- **`@bot join`** inside an existing thread: the bot reads the thread so far
  and then sees every message in it, answering when it has something to add.
  **`@bot leave`** stops that.
- **DMs** work without mentions.

## Admin commands (superuser only)

The superuser is set by `SUPERUSER` and can't be changed from chat. Admin
commands only work in encrypted rooms, from a device the bot has verified
(see `setup trust` below). Anyone else's `!` messages are ignored.

| Command | Effect |
|---|---|
| `!allow user @someone:server` | They may invite the bot, DM it, and mention it anywhere |
| `!allow room !id:server` or `!allow room here` | Anyone in the room may mention it |
| `!deny user …` / `!deny room …` | Remove from the allowlist |
| `!allowlist` | Show the superuser, allowed users and rooms |
| `!proposals` | List pending proposals |
| `!confirm` / `!cancel` | Apply or discard the pending proposals in this thread |

You can also ask in plain language ("let @bob:server use you"). Claude can
only *propose* the change. The bot posts the exact command and applies it
only after you reply `!confirm` in that thread from a verified device. ✅
reactions don't work for this, because clients send reactions unencrypted
and they carry no device proof.

Invites: the bot joins when invited by the superuser or an allowed user
(and allows that room), or when the room is already allowed. Other invites
are rejected.

## Local development

```sh
uv sync
uv run pytest                      # unit tests
uv run ruff check && uv run ruff format --check
```

Start the dev homeserver (Synapse on :8008, Element on :8080) and create users:

```sh
docker compose --profile dev up -d synapse element
scripts/dev-register.sh bot botpass
scripts/dev-register.sh admin adminpass --admin
uv run pytest tests/integration    # E2EE end-to-end tests, Claude replaced by a fake
```

## Running the bot

1. `cp .env.example .env` and fill it in. For the dev homeserver the defaults
   work. For `AGENT=claude` set `CLAUDE_CODE_OAUTH_TOKEN` (from
   `claude setup-token`) or `ANTHROPIC_API_KEY`.
2. Build, then log the bot in once. This writes `/data/credentials.json` and
   the E2EE store:
   ```sh
   docker compose build
   docker compose run --rm -e BOT_PASSWORD=botpass setup login
   ```
3. Log in as the superuser (Element at http://localhost:8080 for dev) and
   trust that session. Find its session ID and key in Element under
   Settings → Sessions, or Settings → Security & Privacy → Cryptography.
   `setup trust` refuses if the key doesn't match what the homeserver reports.
   ```sh
   docker compose run --rm setup devices @admin:localhost
   docker compose run --rm setup trust @admin:localhost <DEVICE_ID> "<session key>"
   ```
   Repeat for each device you'll send admin commands from. matrix-nio has no
   cross-signing support, so each device is trusted on its own.
4. Start it: `docker compose up -d bot`, then `docker compose logs -f bot`.
5. From the superuser account, create an encrypted room, invite the bot, and
   mention it.

Stop the bot (`docker compose stop bot`) before running any `setup` command.

matrix-commander also works for the one-time login (`matrix-commander --login
password … --credentials /data/credentials.json --store /data/store`); it
writes the same credentials keys and store format.

## Security model

- Anyone in an allowed room can prompt Claude, so prompts are untrusted.
- Claude gets only `Read`, `Glob`, `Grep` (confined to a per-thread folder
  under `/work/threads/`), `WebFetch` and `WebSearch`. There's no shell and no
  file writing. A `PreToolUse` hook and the SDK permission callback both
  enforce the folder boundary, so `/data` (Matrix token, E2EE keys) and
  Claude's session files aren't readable.
- Allowlist changes never come from Claude directly; see admin commands above.
- Known gap, tracked for M2 (#11): the Claude credential is in the process
  environment. It's out of reach only because Claude has no shell. Isolate
  it before enabling `Bash` for code review.
