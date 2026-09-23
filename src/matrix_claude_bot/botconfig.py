"""The bot's YAML config: models, MCP servers, subagents, profiles, room mappings.

Secrets are never inline. Values may be `{secret: NAME}` (an environment
variable) or `{file: PATH}` (a mounted file), and strings may interpolate
`${secret:NAME}` / `${file:PATH}`.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml

ModelType = Literal["anthropic", "openai"]
McpType = Literal["builtin", "http", "sse", "stdio"]

NAME_RE = re.compile(r"^[a-z][a-z0-9_-]*$")
TOOL_RE = re.compile(r"^(\*|[A-Za-z0-9_.-]+)$")
SUBAGENT_TOOL_RE = re.compile(r"^(mcp__[a-z][a-z0-9_-]*__(\*|[A-Za-z0-9_.-]+)|[A-Z][A-Za-z]+)$")
INTERP_RE = re.compile(r"\$\{(secret|file):([^}]+)\}")
BUILTIN_SERVERS = {"matrix"}
RESERVED_SERVERS = {"admin", "review"}  # the bot's own in-process servers


class BotConfigError(ValueError):
    def __init__(self, problems: list[str]) -> None:
        super().__init__("invalid bot config:\n- " + "\n- ".join(problems))
        self.problems = problems


@dataclass(frozen=True)
class Secret:
    """A resolved secret. repr() never shows the value."""

    source: str  # "secret:NAME" or "file:PATH"
    value: str = field(repr=False)

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True)
class ModelCfg:
    name: str
    type: ModelType
    model: str
    base_url: str | None = None
    auth_token: Secret | None = None  # anthropic-type routers
    # openai-type upstream key: only a reference here ("secret:NAME" / "file:PATH");
    # the gateway resolves it, so the bot process never holds upstream keys.
    api_key_ref: str | None = None


@dataclass(frozen=True)
class McpCfg:
    name: str
    type: McpType
    tools: tuple[str, ...] = ()
    allow_in_reviews: bool = False
    url: str | None = None
    headers: tuple[tuple[str, str], ...] = ()  # values resolved; may contain secrets
    command: str | None = None
    args: tuple[str, ...] = ()
    env: tuple[tuple[str, str], ...] = ()  # resolved; may contain secrets

    def allows(self, tool: str) -> bool:
        return "*" in self.tools or tool in self.tools


@dataclass(frozen=True)
class SubagentCfg:
    name: str
    description: str
    prompt: str
    tools: tuple[str, ...] = ()
    model: str | None = None  # a models: name


@dataclass(frozen=True)
class ProfileCfg:
    name: str
    models: tuple[str, ...]
    default_model: str | None
    mcp: tuple[str, ...] = ()
    subagents: tuple[str, ...] = ()


@dataclass(frozen=True)
class GatewayCfg:
    url: str
    key: Secret


@dataclass(frozen=True)
class BotConfig:
    models: dict[str, ModelCfg]
    mcp_servers: dict[str, McpCfg]
    subagents: dict[str, SubagentCfg]
    profiles: dict[str, ProfileCfg]
    rooms: dict[str, str]
    gateway: GatewayCfg | None = None
    source: str = "(built-in default)"

    def profile_for_room(self, room_id: str) -> ProfileCfg:
        return self.profiles[self.rooms.get(room_id, "default")]


def default_bot_config() -> BotConfig:
    """M2 behavior: Claude Code's default model, the built-in matrix server."""
    matrix = McpCfg("matrix", "builtin", tools=("fetch_thread", "search_messages", "create_thread"))
    return BotConfig(
        models={},
        mcp_servers={"matrix": matrix},
        subagents={},
        profiles={"default": ProfileCfg("default", (), None, ("matrix",))},
        rooms={},
    )


class _Resolver:
    def __init__(self, env: Mapping[str, str], problems: list[str]) -> None:
        self.env = env
        self.problems = problems

    def _lookup(self, kind: str, ref: str, where: str) -> str | None:
        if kind == "secret":
            if ref not in self.env:
                self.problems.append(f"{where}: secret {ref} is not set")
                return None
            return self.env[ref]
        try:
            return Path(ref).read_text().strip()
        except OSError as err:
            self.problems.append(f"{where}: can't read file {ref} ({err.strerror})")
            return None

    def reference(self, raw: Any, where: str) -> str | None:
        """Validate a secret reference without resolving it."""
        if raw is None:
            return None
        if isinstance(raw, dict) and len(raw) == 1 and next(iter(raw)) in ("secret", "file"):
            kind, ref = next(iter(raw.items()))
            return f"{kind}:{ref}"
        self.problems.append(
            f"{where}: must be {{secret: NAME}} or {{file: PATH}}, not an inline value"
        )
        return None

    def resolve_ref(self, ref: str, where: str) -> str | None:
        kind, _, name = ref.partition(":")
        return self._lookup(kind, name, where)

    def value(self, raw: Any, where: str) -> Secret | None:
        if raw is None:
            return None
        if isinstance(raw, dict) and len(raw) == 1 and next(iter(raw)) in ("secret", "file"):
            kind, ref = next(iter(raw.items()))
            resolved = self._lookup(kind, str(ref), where)
            return None if resolved is None else Secret(f"{kind}:{ref}", resolved)
        self.problems.append(
            f"{where}: must be {{secret: NAME}} or {{file: PATH}}, not an inline value"
        )
        return None

    def string(self, raw: Any, where: str) -> str:
        if isinstance(raw, dict):
            resolved = self.value(raw, where)
            return resolved.value if resolved else ""
        if not isinstance(raw, str | int | float):
            self.problems.append(f"{where}: must be a string")
            return ""

        def sub(m: re.Match[str]) -> str:
            return self._lookup(m.group(1), m.group(2), where) or ""

        return INTERP_RE.sub(sub, str(raw))


def _mapping(raw: Any, where: str, problems: list[str]) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        problems.append(f"{where}: must be a mapping")
        return {}
    return raw


def _strs(raw: Any, where: str, problems: list[str]) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
        problems.append(f"{where}: must be a list of strings")
        return ()
    return tuple(raw)


def parse_bot_config(data: Any, env: Mapping[str, str], source: str = "") -> BotConfig:
    problems: list[str] = []
    r = _Resolver(env, problems)
    root = _mapping(data, "config", problems)
    known = {"gateway", "models", "mcp_servers", "subagents", "profiles", "rooms"}
    for key in root:
        if key not in known:
            problems.append(f"unknown top-level key {key!r}")

    gateway = None
    if (g := root.get("gateway")) is not None:
        g = _mapping(g, "gateway", problems)
        if g.get("upstream_api", "chat_completions") not in ("chat_completions", "responses"):
            problems.append("gateway.upstream_api must be chat_completions or responses")
        key = r.value(g.get("key"), "gateway.key")
        if not g.get("url"):
            problems.append("gateway.url is required")
        elif key is not None:
            gateway = GatewayCfg(str(g["url"]).rstrip("/"), key)

    models: dict[str, ModelCfg] = {}
    for name, m in _mapping(root.get("models"), "models", problems).items():
        where = f"models.{name}"
        m = _mapping(m, where, problems)
        if not NAME_RE.match(str(name)):
            problems.append(f"{where}: invalid name")
        mtype = m.get("type", "anthropic")
        if mtype not in ("anthropic", "openai"):
            problems.append(f"{where}.type must be anthropic or openai")
            continue
        if not m.get("model"):
            problems.append(f"{where}.model is required")
            continue
        if mtype == "openai" and not m.get("base_url"):
            problems.append(f"{where}.base_url is required for type openai")
        if mtype == "openai" and "api_key" not in m:
            problems.append(f"{where}.api_key is required for type openai")
        models[name] = ModelCfg(
            name=name,
            type=mtype,
            model=str(m["model"]),
            base_url=str(m["base_url"]).rstrip("/") if m.get("base_url") else None,
            auth_token=r.value(m.get("auth_token"), f"{where}.auth_token"),
            api_key_ref=r.reference(m.get("api_key"), f"{where}.api_key"),
        )
    if (
        any(m.type == "openai" for m in models.values())
        and gateway is None
        and not any(p.startswith("gateway") for p in problems)
    ):
        problems.append("models of type openai need a gateway: section")

    servers: dict[str, McpCfg] = {}
    for name, s in _mapping(root.get("mcp_servers"), "mcp_servers", problems).items():
        where = f"mcp_servers.{name}"
        s = _mapping(s, where, problems)
        if not NAME_RE.match(str(name)):
            problems.append(f"{where}: invalid name (use lowercase letters, digits, - and _)")
            continue
        stype = s.get("type")
        if name in RESERVED_SERVERS:
            problems.append(f"{where}: the name {name!r} is reserved for the bot's own tools")
            continue
        if name in BUILTIN_SERVERS and stype != "builtin":
            problems.append(f"{where}: {name!r} is the built-in server; use type: builtin")
            continue
        if stype not in ("builtin", "http", "sse", "stdio"):
            problems.append(f"{where}.type must be builtin, http, sse or stdio")
            continue
        if stype == "builtin" and name not in BUILTIN_SERVERS:
            problems.append(f"{where}: unknown builtin (available: {sorted(BUILTIN_SERVERS)})")
            continue
        tools = _strs(s.get("tools"), f"{where}.tools", problems)
        if stype == "builtin" and "tools" not in s:
            tools = ("fetch_thread", "search_messages", "create_thread")
        if stype != "builtin" and not tools:
            problems.append(f'{where}.tools: list the allowed tools (or ["*"] for all)')
        for t in tools:
            if not TOOL_RE.match(t):
                problems.append(f"{where}.tools: invalid tool name {t!r}")
        if stype in ("http", "sse") and not s.get("url"):
            problems.append(f"{where}.url is required")
        if stype == "stdio" and not s.get("command"):
            problems.append(f"{where}.command is required")
        headers = tuple(
            (str(k), r.string(v, f"{where}.headers.{k}"))
            for k, v in _mapping(s.get("headers"), f"{where}.headers", problems).items()
        )
        env_vars = tuple(
            (str(k), r.string(v, f"{where}.env.{k}"))
            for k, v in _mapping(s.get("env"), f"{where}.env", problems).items()
        )
        args = tuple(r.string(a, f"{where}.args[{i}]") for i, a in enumerate(s.get("args") or []))
        servers[name] = McpCfg(
            name=name,
            type=stype,
            tools=tools,
            allow_in_reviews=bool(s.get("allow_in_reviews", stype == "builtin")),
            url=str(s["url"]) if s.get("url") else None,
            headers=headers,
            command=str(s["command"]) if s.get("command") else None,
            args=args,
            env=env_vars,
        )

    subagents: dict[str, SubagentCfg] = {}
    for name, a in _mapping(root.get("subagents"), "subagents", problems).items():
        where = f"subagents.{name}"
        a = _mapping(a, where, problems)
        if not NAME_RE.match(str(name)):
            problems.append(f"{where}: invalid name")
        prompt = a.get("prompt")
        if prompt is None and a.get("prompt_file"):
            try:
                prompt = Path(a["prompt_file"]).read_text()
            except OSError as err:
                problems.append(f"{where}.prompt_file: {err.strerror}")
        if not a.get("description") or not prompt:
            problems.append(f"{where}: description and prompt (or prompt_file) are required")
            continue
        tools = _strs(a.get("tools"), f"{where}.tools", problems)
        for t in tools:
            if not SUBAGENT_TOOL_RE.match(t):
                problems.append(f"{where}.tools: invalid tool {t!r}")
            elif t.startswith("mcp__") and t.split("__")[1] not in servers:
                problems.append(f"{where}.tools: {t} names unknown MCP server")
        if a.get("model") and a["model"] not in models:
            problems.append(f"{where}.model: unknown model {a['model']!r}")
        subagents[name] = SubagentCfg(
            name, str(a["description"]), str(prompt), tools, a.get("model")
        )

    profiles: dict[str, ProfileCfg] = {}
    for name, p in _mapping(root.get("profiles"), "profiles", problems).items():
        where = f"profiles.{name}"
        p = _mapping(p, where, problems)
        pmodels = _strs(p.get("models"), f"{where}.models", problems)
        for m in pmodels:
            if m not in models:
                problems.append(f"{where}.models: unknown model {m!r}")
        default_model = p.get("default_model") or (pmodels[0] if pmodels else None)
        if default_model is not None and default_model not in pmodels:
            problems.append(f"{where}.default_model {default_model!r} is not in its models")
        mcp = _strs(p.get("mcp"), f"{where}.mcp", problems)
        for s in mcp:
            if s not in servers:
                problems.append(f"{where}.mcp: unknown server {s!r}")
        subs = _strs(p.get("subagents"), f"{where}.subagents", problems)
        for a in subs:
            if a not in subagents:
                problems.append(f"{where}.subagents: unknown subagent {a!r}")
            else:
                for t in subagents[a].tools:
                    if t.startswith("mcp__") and t.split("__")[1] not in mcp:
                        problems.append(
                            f"{where}.subagents: {a} uses {t} but the profile lacks that server"
                        )
        profiles[name] = ProfileCfg(name, pmodels, default_model, mcp, subs)
    if "default" not in profiles:
        problems.append("profiles.default is required")

    rooms = {}
    for room, profile in _mapping(root.get("rooms"), "rooms", problems).items():
        if not str(room).startswith("!") or ":" not in str(room):
            problems.append(f"rooms: {room!r} isn't a room id (!id:server)")
        if profile not in profiles:
            problems.append(f"rooms.{room}: unknown profile {profile!r}")
        rooms[str(room)] = str(profile)

    if problems:
        raise BotConfigError(problems)
    return BotConfig(models, servers, subagents, profiles, rooms, gateway, source or "(inline)")


def load_bot_config(path: Path | None, env: Mapping[str, str]) -> BotConfig:
    if path is None or not path.exists():
        return default_bot_config()
    try:
        data = yaml.safe_load(path.read_text())
    except yaml.YAMLError as err:
        raise BotConfigError([f"{path}: {err}"]) from None
    return parse_bot_config(data, env, str(path))
