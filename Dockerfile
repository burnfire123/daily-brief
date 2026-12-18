FROM python:3.13-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

RUN useradd --create-home --uid 1000 app
USER app
WORKDIR /app

RUN curl -fsSL https://claude.ai/install.sh | bash
ENV PATH=/home/app/.local/bin:$PATH \
    DISABLE_AUTOUPDATER=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src

COPY --chown=app src /app/src

CMD ["python", "-m", "daily_brief", "run", "--config", "/config/config.toml"]
