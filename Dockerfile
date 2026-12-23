FROM python:3.12-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

# Install ffprobe (via ffmpeg) and curl for container healthcheck
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install package dependencies first for better Docker layer caching
COPY pyproject.toml LICENSE README.md ./
COPY src ./src
RUN pip install --no-cache-dir .

COPY config ./config
COPY scripts ./scripts

# Run as non-root user
RUN useradd --create-home --shell /bin/bash probe \
    && mkdir -p /app/logs \
    && chown -R probe:probe /app

USER probe

EXPOSE 9108

HEALTHCHECK --interval=15s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -fsS http://localhost:9108/healthz || exit 1

ENTRYPOINT ["stream-probe"]
CMD ["--config", "/app/config/targets.yaml", "--host", "0.0.0.0", "--port", "9108"]
