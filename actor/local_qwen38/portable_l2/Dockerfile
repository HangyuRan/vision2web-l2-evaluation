# Build this image on the same CPU architecture as the target compute nodes.
# The base image supports amd64 and arm64; no ARM-only image archive is reused.
FROM docker.io/library/node:22.23.4-bookworm-slim
ENV DEBIAN_FRONTEND=noninteractive TZ=UTC PIP_BREAK_SYSTEM_PACKAGES=1
RUN apt-get update && apt-get install -y --no-install-recommends \
    bash curl wget git vim nano unzip jq ripgrep ca-certificates \
    build-essential pkg-config libssl-dev libffi-dev \
    python3 python3-pip python3-venv python3-dev \
    postgresql postgresql-client libpq-dev redis-server sqlite3 \
    libsqlite3-dev nginx tmux sudo locales chromium procps util-linux \
    && ln -s /usr/bin/python3 /usr/local/bin/python \
    && mkdir -p /opt/google/chrome \
    && ln -s /usr/bin/chromium /opt/google/chrome/chrome \
    && rm -rf /var/lib/apt/lists/*
RUN npm install -g pnpm typescript ts-node \
    @playwright/cli@0.1.24 @anthropic-ai/claude-code@2.1.221
RUN pip install --no-cache-dir \
    flask fastapi 'uvicorn[standard]' django requests httpx aiohttp \
    sqlalchemy psycopg2-binary redis pymongo celery pytest black ruff Pillow numpy playwright==1.65.0
RUN playwright install --with-deps chromium \
    && playwright-cli install --skills claude --global \
    && playwright-cli install --skills agents --global
ENV PLAYWRIGHT_MCP_SANDBOX=false
RUN mkdir -p /workspace
WORKDIR /workspace
CMD ["/bin/bash"]
