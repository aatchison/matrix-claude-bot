"""Environment-driven configuration."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

AgentKind = Literal["claude", "echo"]


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Config:
    homeserver: str
    bot_user_id: str
    bot_display_name: str
    superuser: str
    data_dir: Path = Path("/data")
    work_dir: Path = Path("/work")
    agent: AgentKind = "claude"
    max_concurrent_runs: int = 2
    run_timeout_s: int = 300
    max_turns: int = 30
    proposal_ttl_s: int = 86400
    github_app_id: int | None = None
    github_app_key_path: Path = Path("/data/github-app.pem")
    github_api: str = "https://api.github.com"
    github_git_base: str = "https://github.com"
    review_timeout_s: int = 600
    review_max_turns: int = 40
    review_max_diff_bytes: int = 400_000
    bot_config_path: Path = Path("/config/bot.yaml")
    claude_cli_path: str | None = None  # None: the CLI bundled with claude-agent-sdk

    @property
    def github_enabled(self) -> bool:
        return self.github_app_id is not None

    @property
    def credentials_path(self) -> Path:
        return self.data_dir / "credentials.json"

    @property
    def store_path(self) -> Path:
        return self.data_dir / "store"

    @property
    def state_path(self) -> Path:
        return self.data_dir / "state.db"


_REQUIRED = {
    "HOMESERVER": "homeserver",
    "BOT_USER_ID": "bot_user_id",
    "BOT_DISPLAY_NAME": "bot_display_name",
    "SUPERUSER": "superuser",
}
_INTS = {
    "MAX_CONCURRENT_RUNS": "max_concurrent_runs",
    "RUN_TIMEOUT_S": "run_timeout_s",
    "MAX_TURNS": "max_turns",
    "PROPOSAL_TTL_S": "proposal_ttl_s",
    "GITHUB_APP_ID": "github_app_id",
    "REVIEW_TIMEOUT_S": "review_timeout_s",
    "REVIEW_MAX_TURNS": "review_max_turns",
    "REVIEW_MAX_DIFF_BYTES": "review_max_diff_bytes",
}


def load_config(env: Mapping[str, str]) -> Config:
    errors: list[str] = []
    kwargs: dict[str, object] = {}
    for var, field in _REQUIRED.items():
        value = env.get(var, "").strip()
        if value:
            kwargs[field] = value
        else:
            errors.append(f"{var} is required")
    for var, field in _INTS.items():
        if var in env:
            try:
                n = int(env[var])
                if n <= 0:
                    raise ValueError
                kwargs[field] = n
            except ValueError:
                errors.append(f"{var} must be a positive integer, got {env[var]!r}")
    if "DATA_DIR" in env:
        kwargs["data_dir"] = Path(env["DATA_DIR"])
    if "WORK_DIR" in env:
        kwargs["work_dir"] = Path(env["WORK_DIR"])
    if env.get("CLAUDE_CLI_PATH"):
        kwargs["claude_cli_path"] = env["CLAUDE_CLI_PATH"]
    if env.get("BOT_CONFIG"):
        kwargs["bot_config_path"] = Path(env["BOT_CONFIG"])
    if "GITHUB_APP_KEY_PATH" in env:
        kwargs["github_app_key_path"] = Path(env["GITHUB_APP_KEY_PATH"])
    for var, field in (("GITHUB_API", "github_api"), ("GITHUB_GIT_BASE", "github_git_base")):
        if env.get(var):
            kwargs[field] = env[var].rstrip("/")
    agent = env.get("AGENT", "claude")
    if agent in ("claude", "echo"):
        kwargs["agent"] = agent
    else:
        errors.append(f"AGENT must be 'claude' or 'echo', got {agent!r}")
    for var in ("BOT_USER_ID", "SUPERUSER"):
        value = env.get(var, "")
        if value and not (value.startswith("@") and ":" in value):
            errors.append(f"{var} must look like @user:server, got {value!r}")
    if errors:
        raise ConfigError("; ".join(errors))
    return Config(**kwargs)  # type: ignore[arg-type]
