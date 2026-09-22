# M3: Config file, models, MCP servers, subagents — Implementation Plan

> **For agentic workers:** each task maps to one GitHub issue in milestone "M3: Config, models & MCP". It ships as one PR and merges only when CI is green. TDD: write the listed tests first.

**Spec:** `docs/superpowers/specs/2026-09-22-m3-config-models-mcp-design.md`

## Global constraints

- Every run sets all of `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `CLAUDE_CODE_OAUTH_TOKEN` and `ANTHROPIC_BASE_URL` in the SDK `env`. Only the credential for that run's endpoint is non-empty.
- Stdio MCPs are launched through `env -i` with only their declared env, plus `PATH` and a per-server `HOME` under `/tmp`.
- MCP tools are exposed only if allowlisted. Review threads keep only servers with `allow_in_reviews: true`, and never get `create_thread`.
- With no config file, the bot behaves as in M2 (an implicit default profile).
- Upstream OpenAI-compatible keys live only in the gateway container.

## Tasks

### T1: Config file (`botconfig.py`)
- Dataclasses: `ModelCfg` (name, type anthropic|openai, model, base_url, auth_token, api_key), `McpCfg` (name, type builtin|http|sse|stdio, url, headers, command, args, env, tools, allow_in_reviews), `SubagentCfg`, `ProfileCfg`, `GatewayCfg`, `BotConfig` (models, mcp_servers, subagents, profiles, rooms, gateway).
- `load_bot_config(path: Path | None, env: Mapping[str, str]) -> BotConfig`. It resolves `{secret: X}`, `{file: P}`, `${secret:X}` and `${file:P}`, runs every validation from the spec, and raises `BotConfigError` with all problems listed. With no path or a missing file it returns `default_bot_config()`.
- `BOT_CONFIG` env var in `Config`. `examples/bot.yaml` as a documented example.
- Deps: `pyyaml`.
- Tests: valid example loads; each validation failure; secret and file resolution plus interpolation; missing secret named in the error; default config.

### T2: Profiles, state and commands
- State: `room_settings(room_id, profile, model)` and `thread_models(thread_key, model)`, with get/set helpers, plus `clear_session(thread_key)` and `clear_seen(thread_key)`.
- `profiles.py`: `resolve(bot_cfg, state, room_id, thread_key, review: bool) -> RunSettings(profile, model: ModelCfg | None, mcp: list[McpCfg], subagents: list[SubagentCfg], stale_model: str | None)`, with the precedence and review stripping from the spec.
- Router and commands:
  - `@bot model` lists the profile's models.
  - `@bot model <name>` must be in the profile. It sets the thread model and returns a reply. If the endpoint changed, it clears the session and seen marker.
  - `!model [name]` and `!profile [name]` are for a trusted superuser only.
- Tests: precedence table; stale override; review stripping; commands and their permissions; the session reset rule (`endpoint_key(model)`).

### T3: Runner wiring
- `AgentRequest.settings: RunSettings | None`. `ClaudeRunner.build_options` sets:
  - `model`;
  - `env` from `run_env(model, gateway, process_env)` (each credential set or blanked explicitly);
  - `mcp_servers` from the profile via `mcp_config(server)`. stdio is wrapped with `env -i`; http/sse get headers. Built-in servers come from T4.
  - `agents` built as `AgentDefinition`, with tools intersected with the run's allowed tools. The `Agent` tool is added to `tools` when subagents exist.
- The fence (`path_allowed`) allows `mcp__<server>__<tool>` only if allowlisted for this run.
- `App` resolves settings per run, posts the one-time stale-model notice, and passes settings through.
- Tests: `run_env` for each endpoint type (every other credential blanked); the stdio wrapper; the MCP allowlist through the fence; subagent tool intersection; review threads drop servers and subagents. A real subprocess test: a fake stdio MCP script run through the wrapper prints its environment, and `ANTHROPIC_API_KEY` is absent.

### T4: Built-in `matrix` MCP server
- `matrix_tools.py`: `build_matrix_server(ctx) -> McpSdkServerConfig`, where `ctx` has the chat client, room_id, requester, review flag, rate limiter and a callback to follow a created thread.
- Tools:
  - `fetch_thread(event_id)` uses `chat.thread_history`, checks the event is in the current room, and labels the output untrusted.
  - `search_messages(query, limit)` uses a new `chat.recent_messages(room, 500)` and filters in memory.
  - `create_thread(title, seed)` uses a new `chat.send_message(room, text)` and returns the new event id, then follows the thread. The limits are 1 per run and 5 per hour per room. It's absent in reviews.
- Membership check: `chat.is_member(room, user)`.
- Tests with a fake chat client for each tool: the room scoping, the membership refusal, the rate limits, and that the review variant has no `create_thread`.

### T5: Gateway sidecar
- `gateway.py`: `render_litellm_config(bot_cfg) -> dict`. Keys become `os.environ/<SECRET_NAME>` references, never values. The master key is `os.environ/GATEWAY_KEY`. `main()` writes the file under `/tmp` and execs `litellm --config … --port 4000`.
- Dockerfile:
  - The bot image adds Node and `uv`, so `npx`/`uvx` MCPs work.
  - A new `gateway` target is based on the bot image, with `litellm[proxy]` pinned.
- Compose: a `gateway` service (profile `gateway`) plus the `./config` mount.
- Integration test (CI job `gateway`): a real LiteLLM container, a fake OpenAI server, and real Claude Code CLI with `ANTHROPIC_BASE_URL` set to the gateway. The fake records the `/chat/completions` request, and the test checks the gateway key is required and the upstream key reaches only the fake.

### T6: E2E + docs
- Synapse e2e: `@bot model` lists; `@bot model sonnet` switches; `!profile` works only for the trusted superuser; `create_thread` posts a seeded thread in the room. Uses EchoRunner extended to call `create_thread` when it's in the prompt.
- README: config reference, secrets, the gateway, the model caveat, the security rules. Independent security review, with fixes, before closing M3.
