FROM node:22-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# 2.1.112 is the last Claude Code release that runs on Node; later ones are native
# binaries that need AVX, which the target CPUs (Athlon II, Celeron J4105) lack.
ARG CLAUDE_CODE_VERSION=2.1.112
RUN npm install -g --omit=optional @anthropic-ai/claude-code@${CLAUDE_CODE_VERSION} \
    && npm cache clean --force

# `daily-brief <command>` inside the container, e.g. docker compose exec daily-brief daily-brief accounts
RUN printf '#!/bin/sh\nexec python3 -m daily_brief "$@"\n' > /usr/local/bin/daily-brief \
    && chmod +x /usr/local/bin/daily-brief

USER node
WORKDIR /app
ENV DISABLE_AUTOUPDATER=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    DAILY_BRIEF_CONFIG=/config/config.json

COPY --chown=node src /app/src
# The server copies these out of each new image (deploy/update.sh).
COPY deploy /app/deploy

# Shown by /monitor and in the deploy notice: short hash, subject and time of the commit.
ARG VERSION=dev
LABEL daily-brief.version=$VERSION

CMD ["daily-brief", "run"]
