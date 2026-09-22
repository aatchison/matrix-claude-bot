# matrix-claude-bot — Milestone 3 design: config file, models, MCP servers, subagents

Date: 2026-09-22
Status: approved 2026-09-22
Builds on: M1 and M2 specs

## Goal

Everything the agent can use is declared in one config file: model
endpoints, MCP servers, Claude subagents, and which rooms get which set.
The file is mounted from disk now and from a k8s ConfigMap later. Secrets
are referenced by name and supplied by env vars or mounted files, which
come from k8s Secrets later. Allowed users can switch a thread's model with
a command. Models can live on Anthropic-compatible endpoints (Anthropic,
Bedrock, Vertex, Anthropic-format routers) or OpenAI-compatible endpoints
(OpenAI, vLLM, Ollama, OpenRouter, internal routers), the latter through a
LiteLLM gateway sidecar.

This is sub-project 1 of 3. Out of scope, each with its own later spec:
other agent CLIs (Codex, Gemini, OpenCode), multiple bot personas, and a
shared room blackboard or workspace.

## Decisions

| Topic | Decision |
|---|---|
| Config format | One YAML file (`BOT_CONFIG`, default `/config/bot.yaml`), validated at startup. Restart to apply changes. |
| Secrets | Only references: `{secret: NAME}` (env var) or `{file: PATH}` (mounted file). A missing secret fails startup with its name. |
| Scoping | Named **profiles** list the allowed models, the default model, MCP servers and subagents. `rooms:` maps a room to a profile; unlisted rooms use `default`. The superuser's `!profile <name>` overrides a room's profile at runtime (stored in state). |
| Model switching | `@bot model <name>` from any allowed user switches the *current thread*, choosing only among the profile's models. `@bot model` lists them. The superuser's `!model <name>` sets the room default. |
| Anthropic-compatible models | Passed to Claude Code through the per-run SDK `env` (`ANTHROPIC_BASE_URL`, auth token, `ANTHROPIC_MODEL`) and the `model` option. |
| OpenAI-compatible models | Served by a LiteLLM **gateway sidecar**, which offers Anthropic `/v1/messages` to Claude Code and calls the upstream in OpenAI format. The bot generates the gateway config from the same YAML. Upstream keys go only to the gateway. |
| MCP servers | `http`/`sse` (remote), `stdio` (run in the bot container), and the built-in `matrix` server. Each server's tools must be allowlisted explicitly (`tools: [..]`, or `["*"]` if chosen explicitly). |
| Subagents | SDK `AgentDefinition`s (description, prompt, tools, model), enabled per profile. |

Rejected alternatives: config in Matrix room state (editable from chat and
not k8s-native); hot reload (not needed yet); our own agent loop for
OpenAI models (it would duplicate Claude Code's tools and the workspace
fence; the Codex-style harness belongs to sub-project 2).

## Config schema

```yaml
gateway:                                  # needed only if any model has type: openai
  url: http://gateway:4000                # where Claude Code reaches LiteLLM
  key: {secret: GATEWAY_KEY}              # shared by bot and gateway; not an upstream key

models:
  opus:    {type: anthropic, model: claude-opus-5-5}   # default Anthropic endpoint + ANTHROPIC_API_KEY
  sonnet:  {type: anthropic, model: claude-sonnet-5}
  router:  {type: anthropic, model: claude-sonnet-5, base_url: https://llm.internal,
            auth_token: {secret: ROUTER_TOKEN}}
  gpt:     {type: openai, model: gpt-5, base_url: https://api.openai.com/v1,
            api_key: {secret: OPENAI_API_KEY}}
  local:   {type: openai, model: qwen3-coder, base_url: http://vllm:8000/v1,
            api_key: {secret: VLLM_KEY}}

mcp_servers:
  matrix:  {type: builtin}
  linear:  {type: http, url: https://mcp.linear.app/mcp,
            headers: {Authorization: "Bearer ${secret:LINEAR_TOKEN}"},
            tools: [list_issues, get_issue]}
  k8s:     {type: stdio, command: npx, args: [-y, kubernetes-mcp-server, --read-only],
            env: {KUBECONFIG: {file: /secrets/kubeconfig}},
            tools: ["*"], allow_in_reviews: false}

subagents:
  k8s-expert:
    description: Answers Kubernetes questions using the cluster MCP.
    prompt: "You are a Kubernetes specialist..."      # or prompt_file: /config/k8s.md
    tools: [Read, Grep, "mcp__k8s__*"]
    model: sonnet

profiles:
  default: {models: [opus, sonnet], default_model: opus, mcp: [matrix]}
  ops:     {models: [opus, sonnet, gpt], default_model: sonnet,
            mcp: [matrix, k8s, linear], subagents: [k8s-expert]}

rooms:
  "!abc:server": ops
```

Validation fails startup on: unknown references (a profile naming a
missing model, server or subagent; a subagent naming a missing model); a
`default_model` not in the profile's `models`; `type: openai` models
without a `gateway`; secrets that don't resolve; server names that aren't
`^[a-z][a-z0-9_-]*$`; and tool names that aren't allowed.

If no config file exists, the bot runs as in M2. It builds one implicit
profile (`default`) with Claude Code's default model, the built-in
`matrix` server, and no subagents.

`${secret:NAME}` / `${file:PATH}` inside strings (headers, args) is
interpolated. `{secret: NAME}` / `{file: PATH}` works as a whole value.

## Behavior

**Effective settings for a run** (`profiles.resolve(room, thread) -> RunSettings`):
1. Profile = the runtime override from `!profile`, else `rooms:`, else `default`.
2. Model = the thread override from `@bot model`, else the room default
   from `!model`, else the profile's `default_model`. A stored override
   that's no longer in the profile (config changed) falls back to the
   default, and the bot says so once in the thread.
3. Tools = the M1/M2 builtins, plus MCP servers from the profile (each
   limited to its allowlisted tools, exposed as `mcp__<server>__<tool>`),
   plus the Agent tool if the profile has subagents.
4. In **review threads**: drop every MCP server except those with
   `allow_in_reviews: true`, and every subagent whose tools reference a
   dropped server. The built-in `matrix` server defaults to
   `allow_in_reviews: true` for `fetch_thread`/`search_messages` only;
   `create_thread` is never available in reviews.

**Commands**
- `@bot model`: lists the profile's models (the current one marked;
  gateway models marked "via gateway: tool use may be less reliable").
- `@bot model <name>`: switches this thread. If the new model's endpoint
  differs from the old one's (different `type`, or different
  `base_url`/gateway), the thread's Claude session is reset (sessions
  don't carry across providers) and its `thread_seen` marker is cleared,
  so the next run reads the whole thread again.
- `!model <name>` (superuser): sets the room default. `!model` shows it.
- `!profile <name>` (superuser): sets the room's profile. `!profile` shows
  the current one and lists the available profiles.

**Built-in `matrix` MCP server** (in-process, same process as the nio
client):
- `fetch_thread(event_id)`: returns the messages of a thread *in the
  current room* (root plus the latest 100), each labelled by sender.
- `search_messages(query, limit=20)`: case-insensitive substring search
  over the current room's recent history (the latest 500 events, fetched
  and decrypted through the bot's client). Held in memory only; nothing is
  written to disk.
- `create_thread(title, seed)`: posts a new top-level message
  `**{title}**\n\n{seed}` in the current room and follows it. At most 1
  per run and 5 per hour per room. Never available in review threads.
- Access check on every call: the requesting user (the sender of the
  triggering message) must still be joined to the room. Tools can't reach
  other rooms. Tool output is marked as untrusted chat content.

**Subagents**: passed as SDK `agents={name: AgentDefinition(...)}`. A
subagent's `tools` must be a subset of the run's allowed tools (checked
per run, and intersected silently if the review-thread rule dropped
some). The `PreToolUse` hook and `can_use_tool` apply to subagent tool
calls too, so the workspace fence still holds.

**Model endpoints**
- `type: anthropic`: the SDK gets `model=<model>` and `env` containing
  `ANTHROPIC_BASE_URL` (if set) and `ANTHROPIC_AUTH_TOKEN` or
  `ANTHROPIC_API_KEY` (if set; otherwise the process's own
  `ANTHROPIC_API_KEY` / `CLAUDE_CODE_OAUTH_TOKEN`).
- `type: openai`: the SDK gets `model=<config name>` and `env`
  `ANTHROPIC_BASE_URL=<gateway.url>`, `ANTHROPIC_AUTH_TOKEN=<gateway key>`.
  The gateway maps the config name to `openai/<model>` at `base_url`, with
  its own upstream key.

**Gateway sidecar**: the same image, with entrypoint
`python -m matrix_claude_bot.gateway`. It renders a LiteLLM
`config.yaml` from `BOT_CONFIG` (only `type: openai` models, with keys as
`os.environ/…` references, never written to disk), then execs
`litellm --config … --port 4000`. LiteLLM is installed only in a separate
`gateway` image target, so the bot image stays small. Compose adds a
`gateway` service. In k8s it's a sidecar container in the same pod,
listening on localhost.

## Security rules

1. **Review threads**: no MCP server without `allow_in_reviews: true`, no
   `create_thread`, no admin tool (as in M2), and no subagent that would
   bring back a dropped tool. MCP tools that send data out are
   exfiltration channels for private code.
2. **Secret placement**: upstream model keys live only in the gateway's
   environment. MCP secrets go only to that MCP's subprocess env or
   request headers. Nothing secret goes into prompts. Claude still has no
   shell.
3. **Tool allowlists**: MCP tools are exposed only if listed. `"*"` has
   to be written explicitly in the config.
4. **Stdio MCPs** run with the bot container's privileges. The docs
   recommend read-only server modes, and the k8s manifest (later) runs the
   container non-root with a read-only root filesystem.
5. **Matrix tools** only read or post in the current room, and check the
   requester's membership on every call.
6. **No credential leaks across endpoints.** The SDK merges a run's
   `env` over the bot process's environment. Every run therefore sets
   *all* of `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`,
   `CLAUDE_CODE_OAUTH_TOKEN` and `ANTHROPIC_BASE_URL` explicitly. The
   credential meant for that endpoint is set, and the others are blanked.
   A run through the gateway or a router never carries the real Anthropic
   key.
7. **Stdio MCP isolation.** The Claude CLI launches stdio MCP servers
   with its own environment merged in, which includes the model
   credentials. The bot launches each one through
   `python -m matrix_claude_bot.mcp_launch --keep NAME… -- command args`,
   which keeps only `PATH`, a per-server `HOME`, and the declared
   variables. Declared values travel through the environment, never argv.
   This stops accidental leaks, such as packages that log or report their
   environment. It doesn't isolate hostile code: a stdio MCP runs as the
   same OS user and could read the CLI's `/proc/<pid>/environ`. **Stdio
   MCPs are trusted code.** Untrusted servers belong in their own
   container, reached as `type: http`. Tests check that a fake stdio MCP
   can't see `ANTHROPIC_API_KEY`, and a real Claude Code run checks that a
   router receives only its own token.
8. **Commands**: `model` only chooses among the profile's models, so what
   an allowed user can select (and so what data goes to which provider) is
   controlled by the config. `!model` and `!profile` need a trusted
   superuser.

## Components

| Module | Responsibility |
|---|---|
| `botconfig.py` (new) | Schema (dataclasses), YAML loading, secret resolution, cross-reference validation. `load_bot_config(path, env) -> BotConfig`. |
| `profiles.py` (new) | `resolve(room, thread) -> RunSettings(profile, model, mcp_servers, allowed_tools, agents, env)`, applying the review-thread rules. |
| `matrix_tools.py` (new) | The built-in MCP server (`create_sdk_mcp_server`), bound per run to room, requester and thread; rate limiter. |
| `gateway.py` (new) | Renders the LiteLLM config and execs LiteLLM. |
| `state.py` | Tables `room_settings(room_id, profile, model)` and `thread_models(thread_key, model)`. |
| `router.py` / `commands.py` | `@bot model [name]`, `!model [name]`, `!profile [name]`. |
| `agent.py` | `AgentRequest.settings: RunSettings`. `build_options` uses the model, env, MCP servers, allowed tools and agents from settings. The fence allows allowlisted `mcp__*` tools. |
| `app.py` | Resolves settings per run; resets the session on an endpoint change. |
| `docker/Dockerfile` | Adds Node (for `npx` MCPs) and `uv`/`uvx` to the bot image, plus a `gateway` build target with LiteLLM. |
| `compose.yaml` | `./config` mount, `gateway` service (profile `gateway`), and an example config. |

## Testing

- **Unit:**
  - Config validation (every failure listed above).
  - Secret resolution, including interpolation.
  - `profiles.resolve` precedence, and stale overrides.
  - Review-thread stripping.
  - Tool allowlist → fence.
  - The command permission matrix.
  - Session reset on an endpoint change.
  - Matrix tools: room scoping, membership check, rate limits, no
    `create_thread` in reviews.
  - LiteLLM config rendering, with no secret values in the file.
  - Per-run env blanks every credential except the intended one, for each
    endpoint type.
  - The stdio wrapper passes only declared variables.
- **Integration:**
  - A fake stdio MCP server (a tiny Python MCP) and a fake HTTP MCP,
    reached through real Claude Code and checked with EchoRunner-style
    fakes for wiring. A unit test covers `build_options` output.
  - **A fake OpenAI-compatible server behind a real LiteLLM container**,
    with real Claude Code pointed at the gateway. This proves the request
    path (Claude Code → LiteLLM `/v1/messages` → OpenAI
    `/chat/completions`), with auth forwarded only at the gateway.
  - Synapse end to end: `@bot model sonnet` switches, `!profile` requires
    a trusted superuser, and `create_thread` posts a seeded thread.
- **Manual:** one real run through an OpenAI-compatible endpoint, and one
  real stdio MCP (for example a read-only filesystem or fetch server).
