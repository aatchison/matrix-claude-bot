"""Daemon entrypoint: python -m matrix_claude_bot"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys

from matrix_claude_bot.access import Access
from matrix_claude_bot.agent import AgentRunner, ClaudeRunner, Dispatcher, EchoRunner
from matrix_claude_bot.app import App
from matrix_claude_bot.botconfig import BotConfigError, load_bot_config
from matrix_claude_bot.config import Config, ConfigError, load_config
from matrix_claude_bot.github import GitHubClient
from matrix_claude_bot.matrix_client import NioChatClient
from matrix_claude_bot.router import Router
from matrix_claude_bot.state import State

log = logging.getLogger("matrix_claude_bot")
SHUTDOWN_GRACE_S = 30


def build_github(cfg: Config) -> GitHubClient | None:
    if cfg.github_app_id is None:
        return None
    key = cfg.github_app_key_path.read_text()
    return GitHubClient(cfg.github_app_id, key, cfg.github_api)


async def run() -> int:
    try:
        cfg = load_config(os.environ)
    except ConfigError as err:
        log.error("config error: %s", err)
        return 2
    if not cfg.credentials_path.exists():
        log.error("%s missing; run `setup login` first", cfg.credentials_path)
        return 2

    try:
        bot = load_bot_config(cfg.bot_config_path, os.environ)
    except BotConfigError as err:
        log.error("%s", err)
        return 2
    try:
        github = build_github(cfg)
    except OSError as err:
        log.error("GITHUB_APP_ID is set but the App key can't be read: %s", err)
        return 2
    state = State(cfg.state_path)
    runner: AgentRunner = EchoRunner() if cfg.agent == "echo" else ClaudeRunner(cfg, bot)
    dispatcher = Dispatcher(
        runner, max_concurrent=cfg.max_concurrent_runs, timeout_s=cfg.run_timeout_s
    )
    chat = NioChatClient(cfg)
    router = Router(cfg, state, Access(state, cfg.superuser), bot=bot)
    app = App(cfg, state, router, dispatcher, chat, github=github, bot=bot)
    log.info(
        "starting as %s (agent=%s, superuser=%s, github=%s, config=%s, profiles=%s)",
        cfg.bot_user_id,
        cfg.agent,
        cfg.superuser,
        "on" if github else "off",
        bot.source,
        ",".join(bot.profiles),
    )

    main = asyncio.create_task(chat.start(app.on_event))
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, main.cancel)
    try:
        await main
    except asyncio.CancelledError:
        log.info("shutting down; waiting up to %ss for in-flight runs", SHUTDOWN_GRACE_S)
    finally:
        await app.drain(SHUTDOWN_GRACE_S)
        await chat.close()
        if github is not None:
            await github.close()
        state.close()
    return 0


def main() -> int:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("nio").setLevel(os.environ.get("NIO_LOG_LEVEL", "WARNING"))
    return asyncio.run(run())


if __name__ == "__main__":
    sys.exit(main())
