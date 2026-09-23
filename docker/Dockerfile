FROM python:3.12-slim AS bot

COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /uvx /usr/local/bin/

# libmagic1: matrix-commander (python-magic); git: fetching PRs for review;
# nodejs/npm: Claude Code CLI and npx-launched stdio MCP servers.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libmagic1 git ca-certificates nodejs npm \
    && rm -rf /var/lib/apt/lists/*

# A standalone Claude Code newer than the one bundled with claude-agent-sdk
# (current models need >= 2.1.280). The SDK uses it via CLAUDE_CLI_PATH.
ARG CLAUDE_CODE_VERSION=2.1.280
RUN npm install -g --no-fund --no-audit "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" \
    && npm cache clean --force

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    CLAUDE_CLI_PATH=/usr/local/bin/claude

WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-dev --no-install-project
COPY src ./src
RUN uv sync --locked --no-dev \
    && uv pip install --python /opt/venv/bin/python "matrix-commander>=8,<9"

RUN useradd --create-home --uid 1000 bot \
    && mkdir -p /data /work /home/bot/.claude /config \
    && chown -R bot:bot /data /work /home/bot/.claude
USER bot

ENTRYPOINT ["python", "-m", "matrix_claude_bot"]


# LiteLLM gateway sidecar for OpenAI-compatible models. Holds the upstream keys;
# the bot container never does.
FROM bot AS gateway
USER root
ARG LITELLM_VERSION=1.102.0
RUN uv pip install --python /opt/venv/bin/python "litellm[proxy]==${LITELLM_VERSION}" prisma
USER bot
ENTRYPOINT ["python", "-m", "matrix_claude_bot.gateway"]
