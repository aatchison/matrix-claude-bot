# matrix-claude-bot

A Matrix chatbot backed by Claude Code. It joins allowed rooms, answers
@mentions in threads with per-thread memory, and can follow an existing
thread when asked. A single superuser manages a user/room allowlist from
chat.

- Design: [docs/superpowers/specs/2026-09-22-matrix-claude-bot-design.md](docs/superpowers/specs/2026-09-22-matrix-claude-bot-design.md)
- M1 plan: [docs/superpowers/plans/2026-09-22-m1-basic-matrix.md](docs/superpowers/plans/2026-09-22-m1-basic-matrix.md)

## Development

```sh
uv sync
uv run pytest
uv run ruff check && uv run ruff format --check
```

## Local dev homeserver

```sh
docker compose --profile dev up -d synapse element   # Synapse on :8008, Element on :8080
scripts/dev-register.sh bot botpass
scripts/dev-register.sh admin adminpass --admin
```

## Bot setup

Stop the `bot` service before running setup commands, because only one process may use the E2EE store in `/data/store`.

```sh
docker compose build
# log in once; writes /data/credentials.json and the E2EE store
docker compose run --rm -e BOT_PASSWORD=botpass setup login \
  --homeserver http://synapse:8008 --user @bot:localhost
# trust each superuser device after comparing its session key
docker compose run --rm setup devices @admin:localhost
docker compose run --rm setup trust @admin:localhost <DEVICE_ID> "<session key>"
```

In Element, the session key is under Settings → Sessions (current session) or
Settings → Security & Privacy → Cryptography. `trust` refuses if the key
you pass doesn't match the one the homeserver reports for that device.

matrix-commander also works for the one-time login (`matrix-commander --login
password ... --credentials /data/credentials.json --store /data/store`). It
writes the same credentials keys and store format.
