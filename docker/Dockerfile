FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /usr/local/bin/uv

# libmagic1: needed by matrix-commander (python-magic); git: fetching PRs for review
RUN apt-get update \
    && apt-get install -y --no-install-recommends libmagic1 git ca-certificates \
    && rm -rf /var/lib/apt/lists/*

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-dev --no-install-project
COPY src ./src
RUN uv sync --locked --no-dev \
    && uv pip install --python /opt/venv/bin/python "matrix-commander>=8,<9"

RUN useradd --create-home --uid 1000 bot \
    && mkdir -p /data /work /home/bot/.claude \
    && chown -R bot:bot /data /work /home/bot/.claude
USER bot

ENTRYPOINT ["python", "-m", "matrix_claude_bot"]
