import pytest
import yaml

from matrix_claude_bot.botconfig import BotConfigError
from matrix_claude_bot.gateway import MASTER_KEY_VAR, render
from tests.unit.test_botconfig import EXAMPLE


def test_render_only_openai_models_without_secret_values():
    data = yaml.safe_load(EXAMPLE.read_text())
    config, env = render(data, {"GATEWAY_KEY": "gw-secret", "OPENAI_API_KEY": "sk-openai"})
    assert [m["model_name"] for m in config["model_list"]] == ["gpt"]
    params = config["model_list"][0]["litellm_params"]
    assert params == {
        "model": "openai/gpt-5",
        "api_base": "https://api.openai.com/v1",
        "api_key": "os.environ/GATEWAY_UPSTREAM_GPT",
    }
    assert config["general_settings"]["master_key"] == f"os.environ/{MASTER_KEY_VAR}"
    assert config["litellm_settings"]["use_chat_completions_url_for_anthropic_messages"] is True
    dumped = yaml.safe_dump(config)
    assert "gw-secret" not in dumped and "sk-openai" not in dumped
    assert env == {MASTER_KEY_VAR: "gw-secret", "GATEWAY_UPSTREAM_GPT": "sk-openai"}


def test_gateway_does_not_need_bot_side_secrets():
    data = {
        "gateway": {"url": "http://gw", "key": {"secret": "GK"}},
        "models": {
            "gpt": {
                "type": "openai",
                "model": "m",
                "base_url": "http://u/v1",
                "api_key": {"secret": "UK"},
            }
        },
        "mcp_servers": {
            "linear": {
                "type": "http",
                "url": "u",
                "headers": {"A": "${secret:LINEAR_TOKEN}"},
                "tools": ["x"],
            }
        },
    }
    _, env = render(data, {"GK": "g", "UK": "u"})  # no LINEAR_TOKEN needed
    assert env["GATEWAY_UPSTREAM_GPT"] == "u"


def test_render_errors():
    with pytest.raises(BotConfigError, match="no type: openai models"):
        render({"gateway": {"url": "u", "key": {"secret": "GK"}}}, {"GK": "g"})
    with pytest.raises(BotConfigError, match="secret UK is not set"):
        render(
            {
                "gateway": {"url": "u", "key": {"secret": "GK"}},
                "models": {
                    "gpt": {
                        "type": "openai",
                        "model": "m",
                        "base_url": "b",
                        "api_key": {"secret": "UK"},
                    }
                },
            },
            {"GK": "g"},
        )


@pytest.mark.parametrize(
    ("gateway", "env"),
    [
        (None, {}),
        ({"url": "http://gw"}, {}),
        ({"url": "http://gw", "key": {"secret": "GK"}}, {"GK": ""}),
    ],
)
def test_gateway_refuses_to_run_without_a_key(gateway, env):
    data = {
        "models": {
            "gpt": {
                "type": "openai",
                "model": "m",
                "base_url": "http://u/v1",
                "api_key": {"secret": "UK"},
            }
        }
    }
    if gateway is not None:
        data["gateway"] = gateway
    with pytest.raises(BotConfigError, match="gateway.key is required"):
        render(data, {"UK": "u", **env})
