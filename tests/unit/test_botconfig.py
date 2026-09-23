from pathlib import Path

import pytest
import yaml

from matrix_claude_bot.botconfig import (
    BotConfigError,
    default_bot_config,
    load_bot_config,
    parse_bot_config,
)

ENV = {"GATEWAY_KEY": "gw-secret", "OPENAI_API_KEY": "sk-openai", "LINEAR_TOKEN": "lin"}
EXAMPLE = Path(__file__).parents[2] / "examples" / "bot.yaml"


def base(**overrides):
    cfg = {
        "models": {"opus": {"type": "anthropic", "model": "claude-opus-5-5"}},
        "mcp_servers": {"matrix": {"type": "builtin"}},
        "profiles": {"default": {"models": ["opus"], "mcp": ["matrix"]}},
    }
    cfg.update(overrides)
    return cfg


def problems(data, env=ENV):
    with pytest.raises(BotConfigError) as err:
        parse_bot_config(data, env)
    return "\n".join(err.value.problems)


def test_example_config_loads():
    cfg = load_bot_config(EXAMPLE, ENV)
    assert set(cfg.models) == {"opus", "sonnet", "gpt"}
    assert cfg.gateway.url == "http://gateway:4000"
    assert cfg.gateway.key.value == "gw-secret"
    assert cfg.models["gpt"].api_key_ref == "secret:OPENAI_API_KEY"
    assert cfg.profile_for_room("!any:x").default_model == "opus"


def test_secret_repr_hides_value():
    cfg = load_bot_config(EXAMPLE, ENV)
    assert "gw-secret" not in repr(cfg)
    assert "sk-openai" not in repr(cfg.models["gpt"])


def test_bot_does_not_need_upstream_openai_key():
    env = {k: v for k, v in ENV.items() if k != "OPENAI_API_KEY"}
    cfg = load_bot_config(EXAMPLE, env)
    assert cfg.models["gpt"].api_key_ref == "secret:OPENAI_API_KEY"


def test_missing_file_gives_default():
    cfg = load_bot_config(Path("/nonexistent/bot.yaml"), {})
    assert cfg == default_bot_config()
    assert cfg.profile_for_room("!r:x").mcp == ("matrix",)


def test_secret_file_and_interpolation(tmp_path):
    (tmp_path / "kubeconfig").write_text("apiVersion: v1\n")
    cfg = parse_bot_config(
        base(
            mcp_servers={
                "matrix": {"type": "builtin"},
                "linear": {
                    "type": "http",
                    "url": "https://mcp.linear.app/mcp",
                    "headers": {"Authorization": "Bearer ${secret:LINEAR_TOKEN}"},
                    "tools": ["list_issues"],
                },
                "k8s": {
                    "type": "stdio",
                    "command": "npx",
                    "args": ["-y", "kubernetes-mcp-server"],
                    "env": {"KUBECONFIG_DATA": {"file": str(tmp_path / "kubeconfig")}},
                    "tools": ["*"],
                },
            }
        ),
        ENV,
    )
    assert dict(cfg.mcp_servers["linear"].headers) == {"Authorization": "Bearer lin"}
    assert dict(cfg.mcp_servers["k8s"].env) == {"KUBECONFIG_DATA": "apiVersion: v1"}
    assert cfg.mcp_servers["k8s"].allows("anything")
    assert not cfg.mcp_servers["linear"].allows("delete_issue")
    assert cfg.mcp_servers["matrix"].allow_in_reviews is True
    assert cfg.mcp_servers["k8s"].allow_in_reviews is False


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (base(profiles={}), "profiles.default is required"),
        (base(profiles={"default": {"models": ["nope"]}}), "unknown model 'nope'"),
        (
            base(profiles={"default": {"models": ["opus"], "default_model": "x"}}),
            "default_model 'x' is not in its models",
        ),
        (base(profiles={"default": {"models": ["opus"], "mcp": ["ghost"]}}), "unknown server"),
        (
            base(
                models={
                    "gpt": {
                        "type": "openai",
                        "model": "gpt-5",
                        "base_url": "u",
                        "api_key": {"secret": "OPENAI_API_KEY"},
                    }
                },
                profiles={"default": {"models": ["gpt"]}},
            ),
            "need a gateway",
        ),
        (
            base(
                models={
                    "gpt": {
                        "type": "openai",
                        "model": "gpt-5",
                        "base_url": "u",
                        "api_key": "sk-inline-oops",
                    }
                }
            ),
            "not an inline value",
        ),
        (
            base(gateway={"url": "http://g", "key": {"secret": "MISSING"}}),
            "secret MISSING is not set",
        ),
        (
            base(
                mcp_servers={
                    "matrix": {"type": "builtin"},
                    "x": {"type": "http", "url": "https://x"},
                }
            ),
            "list the allowed tools",
        ),
        (base(mcp_servers={"Bad Name": {"type": "http"}}), "invalid name"),
        (base(mcp_servers={"other": {"type": "builtin"}}), "unknown builtin"),
        (base(mcp_servers={"review": {"type": "http", "url": "u", "tools": ["*"]}}), "reserved"),
        (
            base(mcp_servers={"admin": {"type": "stdio", "command": "x", "tools": ["*"]}}),
            "reserved",
        ),
        (
            base(mcp_servers={"matrix": {"type": "http", "url": "u", "tools": ["*"]}}),
            "use type: builtin",
        ),
        (base(rooms={"general": "default"}), "isn't a room id"),
        (base(rooms={"!r:x": "ops"}), "unknown profile 'ops'"),
        (base(extra=1), "unknown top-level key 'extra'"),
        (
            base(subagents={"s": {"description": "d", "prompt": "p", "tools": ["mcp__ghost__x"]}}),
            "unknown MCP server",
        ),
        (
            base(
                mcp_servers={
                    "matrix": {"type": "builtin"},
                    "k8s": {"type": "stdio", "command": "x", "tools": ["*"]},
                },
                subagents={"s": {"description": "d", "prompt": "p", "tools": ["mcp__k8s__*"]}},
                profiles={"default": {"models": ["opus"], "mcp": ["matrix"], "subagents": ["s"]}},
            ),
            "the profile lacks that server",
        ),
    ],
)
def test_validation_errors(data, expected):
    assert expected in problems(data)


def test_all_problems_reported_at_once():
    text = problems(base(profiles={"default": {"models": ["a", "b"]}}, rooms={"bad": "x"}))
    assert "'a'" in text and "'b'" in text and "isn't a room id" in text


def test_bad_yaml(tmp_path):
    p = tmp_path / "bot.yaml"
    p.write_text("models: [unclosed")
    with pytest.raises(BotConfigError):
        load_bot_config(p, {})


def test_yaml_round_trip(tmp_path):
    p = tmp_path / "bot.yaml"
    p.write_text(yaml.safe_dump(base()))
    assert load_bot_config(p, {}).models["opus"].model == "claude-opus-5-5"
