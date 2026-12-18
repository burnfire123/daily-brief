FROM node:22-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# 2.1.112 is the last Claude Code release that runs on Node; later ones are native
# binaries that need AVX, which the target CPUs (Athlon II, Celeron J4105) lack.
ARG CLAUDE_CODE_VERSION=2.1.112
RUN npm install -g --omit=optional @anthropic-ai/claude-code@${CLAUDE_CODE_VERSION} \
    && npm cache clean --force

USER node
WORKDIR /app
ENV DISABLE_AUTOUPDATER=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src

COPY --chown=node src /app/src

CMD ["python3", "-m", "daily_brief", "run", "--config", "/config/config.json"]
