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
- **`@bot review owner/repo#123`** (or a PR URL): the bot fetches the PR and
  posts a review in the thread. See [PR reviews](#pr-reviews).
- **`@bot model`** lists the models this room allows, and **`@bot model <name>`**
  switches the current thread. See [Configuration](#configuration).
- The bot has room tools of its own. It can read another thread in the room,
  search recent room messages, and **start a new thread with a summary**
  ("summarize this into a new thread").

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
| `!confirm` / `!cancel` | Apply or discard the pending proposals in this thread, and post or discard its pending PR review |
| `!model [name]` | Show or set this room's default model |
| `!profile [name]` | Show or set this room's profile |

You can also ask in plain language ("let @bob:server use you"). Claude can
only *propose* the change. The bot posts the exact command and applies it
only after you reply `!confirm` in that thread from a verified device. ✅
reactions don't work for this, because clients send reactions unencrypted
and they carry no device proof.

Invites: the bot joins when invited by the superuser or an allowed user
(and allows that room), or when the room is already allowed. Other invites
are rejected.

## Configuration

Models, MCP servers, subagents and per-room profiles live in one YAML file,
`config/bot.yaml`. It's mounted at `/config/bot.yaml` (compose) and becomes
a ConfigMap in k8s. See [`examples/bot.yaml`](examples/bot.yaml) for every
option. Without the file, the bot uses Claude Code's default model and the
built-in `matrix` tools.

**Secrets are never written in the file.**
- `{secret: NAME}` reads an environment variable.
- `{file: /secrets/x}` reads a mounted file.
- `"Bearer ${secret:NAME}"` interpolates inside strings.

In k8s, those come from Secrets. A secret that's missing stops startup with
its name in the error.

**Profiles** decide what each room gets:

```yaml
profiles:
  default: {models: [opus, sonnet], default_model: opus, mcp: [matrix]}
  ops:     {models: [opus, sonnet, gpt], mcp: [matrix, k8s], subagents: [k8s-expert]}
rooms:
  "!abc:server": ops          # unlisted rooms use default; !profile overrides at runtime
```

**Models**
- `type: anthropic` covers Anthropic, Bedrock or Vertex through Claude Code,
  or any Anthropic-format router (`base_url` plus `auth_token`).
- `type: openai` covers any OpenAI-compatible endpoint (OpenAI, vLLM, Ollama,
  OpenRouter, internal routers). These go through the **gateway** sidecar,
  which is LiteLLM translating Anthropic's API to OpenAI's.
  - Upstream keys live only in the gateway container (`.local/gateway.env`),
    never in the bot.
  - Start it with `docker compose --profile gateway up -d gateway`.
  - Non-Claude models behind the gateway handle chat fine. Tool use (file
    reads, MCP, reviews) depends on the model, and `@bot model` flags those
    entries.
  - Switching a thread to a model on a different endpoint starts a fresh
    session, which re-reads the thread.

**MCP servers**
- `type: http`/`sse` (remote), `type: stdio` (run in the bot container,
  e.g. `npx …`/`uvx …`), and the built-in `matrix` server.
- Each server's tools must be listed in `tools:`, or given as `["*"]`
  explicitly.
- Stdio servers only get the environment variables declared for them, so
  they don't see the model credentials. **Treat stdio servers as trusted
  code:** they run as the bot's OS user. Run anything untrusted as its own
  container and connect to it as `type: http`.
- In PR review threads, only servers marked `allow_in_reviews: true` are
  available, because an MCP that can send data out could leak private code.

**Subagents** are Claude subagents with their own prompt, tools and model.
Claude can delegate to them within a thread. Their tools are always a subset
of what the thread allows.

## PR reviews

Anyone who may use the bot can ask it to review a pull request on any repo
the bot's GitHub App is installed on:

```
@bot review acme/widgets#42
@bot review https://github.com/acme/widgets/pull/42
```

The bot fetches the PR, and Claude reads the diff and the code. Claude runs
nothing and has no web access in that thread. The review appears in the
thread with line comments. Follow-up questions in the thread continue the
same review session.

Nothing reaches GitHub until the superuser replies **`!confirm`** in the
thread, from a verified device. The review is then posted as a comment-only
review from `<app>[bot]`. If the PR got new commits after the review, the
bot refuses and asks for a new review. **The bot never approves.** Its
messages link to the PR's *Files changed* page, where a person can approve
with GitHub's own button.

### GitHub App setup

1. Go to GitHub → Settings → Developer settings → GitHub Apps → New GitHub
   App. Leave "Webhook → Active" unchecked. Set these repository
   permissions: **Pull requests: Read and write**, **Contents: Read**,
   **Metadata: Read**.
2. Generate a private key, and install the App on the repos (or org) the
   bot may review.
3. Put the key where the bot can read it, and set the App ID:
   ```sh
   docker compose cp github-app.pem bot:/data/github-app.pem   # or copy into the data volume
   echo GITHUB_APP_ID=123456 >> .env
   docker compose up -d bot
   ```
   The logs should say `github=on`.

Optional settings: `REVIEW_TIMEOUT_S` (600), `REVIEW_MAX_TURNS` (40), and
`REVIEW_MAX_DIFF_BYTES` (400000).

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
- PR reviews:
  - The GitHub App key and tokens stay in the daemon. Claude never gets them.
  - The checkout is fetched with the token passed only through the git
    command's environment, and `.git` is deleted afterwards.
  - Review threads have no web tools, so private code can't be sent out.
  - Posting needs the superuser's `!confirm`, reviews are always
    comment-only, and approval stays a human action on GitHub.
- Every run sets all model credential variables explicitly, and only the
  one for that run's endpoint is non-empty. A router or the gateway never
  receives the real Anthropic key. Upstream OpenAI-compatible keys exist
  only in the gateway container.
- The Claude credential is in the process environment. It's out of reach
  only because Claude has no shell. #11 tracks isolating it before any
  feature enables `Bash`.
