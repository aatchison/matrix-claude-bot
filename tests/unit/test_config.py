from pathlib import Path

import pytest

from matrix_claude_bot.config import ConfigError, load_config

BASE = {
    "HOMESERVER": "http://synapse:8008",
    "BOT_USER_ID": "@bot:localhost",
    "BOT_DISPLAY_NAME": "bot",
    "SUPERUSER": "@admin:localhost",
}


def test_minimal_config_uses_defaults():
    cfg = load_config(BASE)
    assert cfg.superuser == "@admin:localhost"
    assert cfg.agent == "claude"
    assert cfg.max_concurrent_runs == 2
    assert cfg.run_timeout_s == 300
    assert cfg.credentials_path == Path("/data/credentials.json")
    assert cfg.store_path == Path("/data/store")


def test_missing_vars_are_all_reported():
    with pytest.raises(ConfigError) as err:
        load_config({})
    for var in ("HOMESERVER", "BOT_USER_ID", "BOT_DISPLAY_NAME", "SUPERUSER"):
        assert var in str(err.value)


@pytest.mark.parametrize("value", ["abc", "0", "-3"])
def test_bad_ints_rejected(value):
    with pytest.raises(ConfigError, match="RUN_TIMEOUT_S"):
        load_config({**BASE, "RUN_TIMEOUT_S": value})


def test_overrides():
    cfg = load_config({**BASE, "AGENT": "echo", "DATA_DIR": "/tmp/d", "MAX_TURNS": "5"})
    assert cfg.agent == "echo"
    assert cfg.state_path == Path("/tmp/d/state.db")
    assert cfg.max_turns == 5


def test_bad_agent_and_user_ids_rejected():
    with pytest.raises(ConfigError) as err:
        load_config({**BASE, "AGENT": "gpt", "SUPERUSER": "admin"})
    assert "AGENT" in str(err.value)
    assert "SUPERUSER" in str(err.value)


def test_github_config():
    cfg = load_config(BASE)
    assert not cfg.github_enabled
    cfg = load_config(
        {**BASE, "GITHUB_APP_ID": "42", "GITHUB_API": "http://fake/", "REVIEW_TIMEOUT_S": "60"}
    )
    assert cfg.github_enabled and cfg.github_app_id == 42
    assert cfg.github_api == "http://fake"
    assert cfg.github_app_key_path == Path("/data/github-app.pem")
    assert cfg.review_timeout_s == 60
    with pytest.raises(ConfigError, match="GITHUB_APP_ID"):
        load_config({**BASE, "GITHUB_APP_ID": "abc"})
