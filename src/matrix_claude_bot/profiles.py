"""Resolve which profile, model, MCP servers and subagents a run gets."""

from __future__ import annotations

from dataclasses import dataclass

from matrix_claude_bot.botconfig import BotConfig, McpCfg, ModelCfg, ProfileCfg, SubagentCfg
from matrix_claude_bot.state import State

GATEWAY_NOTE = "via gateway: tool use may be less reliable"


@dataclass(frozen=True)
class RunSettings:
    profile: ProfileCfg
    model: ModelCfg | None  # None = Claude Code's default model on the default endpoint
    mcp: tuple[McpCfg, ...]
    subagents: tuple[SubagentCfg, ...]
    review: bool = False
    stale_model: str | None = None  # a stored override no longer allowed by the profile


def endpoint_key(model: ModelCfg | None) -> tuple[str, str]:
    """Runs on different endpoints can't share a Claude session."""
    if model is None:
        return ("anthropic", "")
    if model.type == "openai":
        return ("gateway", "")
    return ("anthropic", model.base_url or "")


def effective_profile(bot: BotConfig, state: State, room_id: str) -> ProfileCfg:
    override = state.room_profile(room_id)
    if override in bot.profiles:
        return bot.profiles[override]
    return bot.profile_for_room(room_id)


def _model_name(
    bot: BotConfig, state: State, profile: ProfileCfg, room_id: str, thread_key: str
) -> tuple[str | None, str | None]:
    stale = None
    for candidate in (state.thread_model(thread_key), state.room_model(room_id)):
        if candidate is None:
            continue
        if candidate in profile.models:
            return candidate, stale
        stale = stale or candidate
    return profile.default_model, stale


def current_model(bot: BotConfig, state: State, room_id: str, thread_key: str) -> ModelCfg | None:
    profile = effective_profile(bot, state, room_id)
    name, _ = _model_name(bot, state, profile, room_id, thread_key)
    return bot.models.get(name) if name else None


def resolve(
    bot: BotConfig, state: State, room_id: str, thread_key: str, review: bool
) -> RunSettings:
    profile = effective_profile(bot, state, room_id)
    name, stale = _model_name(bot, state, profile, room_id, thread_key)
    mcp = [bot.mcp_servers[s] for s in profile.mcp]
    subagents = [bot.subagents[a] for a in profile.subagents]
    if review:
        mcp = [s for s in mcp if s.allow_in_reviews]
        kept = {s.name for s in mcp}
        subagents = [
            a
            for a in subagents
            if all(not t.startswith("mcp__") or t.split("__")[1] in kept for t in a.tools)
        ]
    return RunSettings(
        profile=profile,
        model=bot.models.get(name) if name else None,
        mcp=tuple(mcp),
        subagents=tuple(subagents),
        review=review,
        stale_model=stale,
    )


def describe_models(bot: BotConfig, profile: ProfileCfg, current: ModelCfg | None) -> str:
    if not profile.models:
        return "This room uses Claude Code's default model; no other models are configured."
    lines = [f"Models for profile `{profile.name}`:"]
    for name in profile.models:
        m = bot.models[name]
        mark = " ← current" if current is not None and current.name == name else ""
        note = f" ({GATEWAY_NOTE})" if m.type == "openai" else ""
        lines.append(f"- `{name}`: {m.model}{note}{mark}")
    lines.append("Switch this thread with `model <name>`.")
    return "\n".join(lines)
