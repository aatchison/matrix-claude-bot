"""Gateway sidecar: serve OpenAI-compatible models to Claude Code through LiteLLM.

Reads the same bot config, but only the `gateway` section and `type: openai`
models, so it needs only the gateway key and the upstream keys. The rendered
LiteLLM config references keys as `os.environ/...` and never holds values.

    python -m matrix_claude_bot.gateway      # renders config, execs litellm
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

from matrix_claude_bot.botconfig import BotConfigError, _mapping, _Resolver

MASTER_KEY_VAR = "GATEWAY_MASTER_KEY"
CONFIG_OUT = Path("/tmp/litellm-config.yaml")


def _env_var(model_name: str) -> str:
    return "GATEWAY_UPSTREAM_" + re.sub(r"[^A-Z0-9]", "_", model_name.upper())


def render(data: Any, env: Mapping[str, str]) -> tuple[dict[str, Any], dict[str, str]]:
    """Return (litellm config, env vars to pass to litellm). Config has no secret values."""
    problems: list[str] = []
    r = _Resolver(env, problems)
    root = _mapping(data, "config", problems)
    gw = _mapping(root.get("gateway"), "gateway", problems)
    key = r.value(gw.get("key"), "gateway.key")
    exec_env: dict[str, str] = {}
    if key is not None and key.value:
        exec_env[MASTER_KEY_VAR] = key.value
    elif not any(p.startswith("gateway.key") for p in problems):
        # Without a master key LiteLLM serves unauthenticated requests with our upstream keys.
        problems.append("gateway.key is required (the gateway refuses to run without auth)")
    model_list = []
    for name, m in _mapping(root.get("models"), "models", problems).items():
        if not isinstance(m, dict) or m.get("type") != "openai":
            continue
        ref = r.reference(m.get("api_key"), f"models.{name}.api_key")
        value = r.resolve_ref(ref, f"models.{name}.api_key") if ref else None
        if value is None or not m.get("base_url") or not m.get("model"):
            problems.append(f"models.{name}: needs model, base_url and a resolvable api_key")
            continue
        var = _env_var(name)
        exec_env[var] = value
        model_list.append(
            {
                "model_name": name,
                "litellm_params": {
                    "model": f"openai/{m['model']}",
                    "api_base": str(m["base_url"]).rstrip("/"),
                    "api_key": f"os.environ/{var}",
                },
            }
        )
    if not model_list:
        problems.append("no type: openai models to serve")
    upstream_api = gw.get("upstream_api", "chat_completions")
    if upstream_api not in ("chat_completions", "responses"):
        problems.append("gateway.upstream_api must be chat_completions or responses")
    if problems:
        raise BotConfigError(problems)
    config = {
        "model_list": model_list,
        "general_settings": {"master_key": f"os.environ/{MASTER_KEY_VAR}"},
        "litellm_settings": {
            "drop_params": True,
            "telemetry": False,
            # Most OpenAI-compatible servers (vLLM, Ollama, routers) only speak
            # chat/completions; LiteLLM would otherwise bridge to /v1/responses.
            "use_chat_completions_url_for_anthropic_messages": upstream_api == "chat_completions",
        },
    }
    return config, exec_env


def main() -> None:
    path = Path(os.environ.get("BOT_CONFIG", "/config/bot.yaml"))
    try:
        config, exec_env = render(yaml.safe_load(path.read_text()), os.environ)
    except (OSError, BotConfigError) as err:
        print(f"gateway: {err}", file=sys.stderr)
        sys.exit(2)
    CONFIG_OUT.write_text(yaml.safe_dump(config))
    port = os.environ.get("GATEWAY_PORT", "4000")
    env = {**os.environ, **exec_env}
    print(f"gateway: serving {[m['model_name'] for m in config['model_list']]} on :{port}")
    os.execvpe(
        "litellm",
        ["litellm", "--config", str(CONFIG_OUT), "--host", "0.0.0.0", "--port", port],
        env,
    )


if __name__ == "__main__":
    main()
