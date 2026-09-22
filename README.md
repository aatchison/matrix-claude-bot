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
