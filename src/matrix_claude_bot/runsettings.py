"""Turn resolved RunSettings into Claude Agent SDK options (model, env, MCP, subagents)."""

from __future__ import annotations

import sys
from collections.abc import Callable, Mapping
from typing import Any

from matrix_claude_bot.botconfig import GatewayCfg, McpCfg, ModelCfg
from matrix_claude_bot.profiles import RunSettings

CREDENTIAL_VARS = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "ANTHROPIC_BASE_URL",
)
# Claude Code picks these aliases for background work and subagents ("sonnet", "haiku"...);
# on a router or gateway they must map to a model that endpoint actually serves.
ALIAS_VARS = (
    "ANTHROPIC_MODEL",
    "ANTHROPIC_SMALL_FAST_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_OPUS_MODEL",
)
AGENT_TOOLS = ("Agent", "Task")


def model_id(model: ModelCfg | None) -> str | None:
    if model is None:
        return None
    # The gateway routes by our config name; Anthropic endpoints take the real model id.
    return model.name if model.type == "openai" else model.model


def run_env(
    model: ModelCfg | None, gateway: GatewayCfg | None, process_env: Mapping[str, str]
) -> dict[str, str]:
    """Explicitly set every credential variable. Only this endpoint's credential is non-empty."""
    env = dict.fromkeys(CREDENTIAL_VARS, "")
    if model is None or (model.type == "anthropic" and not model.base_url):
        for var in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"):
            env[var] = process_env.get(var, "")
        if model is not None and model.auth_token is not None:
            env["ANTHROPIC_AUTH_TOKEN"] = model.auth_token.value
        return env
    if model.type == "anthropic":
        env["ANTHROPIC_BASE_URL"] = model.base_url or ""
        if model.auth_token is not None:
            env["ANTHROPIC_AUTH_TOKEN"] = model.auth_token.value
    else:
        if gateway is None:
            raise ValueError(f"model {model.name} needs a gateway")
        env["ANTHROPIC_BASE_URL"] = gateway.url
        env["ANTHROPIC_AUTH_TOKEN"] = gateway.key.value
    target = model_id(model) or ""
    env.update(dict.fromkeys(ALIAS_VARS, target))
    return env


def mcp_config(server: McpCfg) -> dict[str, Any]:
    """SDK mcp_servers entry for an external (non-builtin) server."""
    if server.type in ("http", "sse"):
        return {"type": server.type, "url": server.url, "headers": dict(server.headers)}
    if server.type == "stdio":
        keep = [arg for name, _ in server.env for arg in ("--keep", name)]
        return {
            "type": "stdio",
            "command": sys.executable,
            "args": [
                "-m",
                "matrix_claude_bot.mcp_launch",
                "--home",
                f"/tmp/mcp-home/{server.name}",
                *keep,
                "--",
                server.command or "",
                *server.args,
            ],
            "env": dict(server.env),
        }
    raise ValueError(f"no external config for {server.type} server {server.name}")


def mcp_tool_allowed(settings: RunSettings | None) -> Callable[[str], bool]:
    """Fence check for mcp__<server>__<tool> names in this run."""
    servers = {s.name: s for s in settings.mcp} if settings else {}

    review = bool(settings and settings.review)

    def allowed(tool_name: str) -> bool:
        parts = tool_name.split("__", 2)
        if len(parts) != 3 or parts[0] != "mcp" or parts[1] not in servers:
            return False
        if review and tool_name == "mcp__matrix__create_thread":
            return False
        return servers[parts[1]].allows(parts[2])

    return allowed


def subagent_tools(tools: tuple[str, ...], builtin: set[str], settings: RunSettings) -> list[str]:
    """A subagent can't have tools the run itself doesn't allow."""
    allowed = mcp_tool_allowed(settings)
    servers = {s.name for s in settings.mcp}
    out = []
    for t in tools:
        if t.startswith("mcp__"):
            server = t.split("__")[1]
            if (t.endswith("__*") and server in servers) or allowed(t):
                out.append(t)
        elif t in builtin:
            out.append(t)
    return out
