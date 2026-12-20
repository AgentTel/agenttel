# Build stage: install deps in a separate layer for caching
FROM python:3.12-slim AS builder

WORKDIR /build
# The lock compiled from requirements.in: every package pinned, each file checked against its hash.
COPY requirements.txt .
RUN pip install --no-cache-dir --require-hashes --prefix=/install -r requirements.txt

# Runtime stage: minimal image
FROM python:3.12-slim

# Security: non-root user
RUN groupadd -r agenttel && useradd -r -g agenttel -d /app -s /sbin/nologin agenttel

WORKDIR /app

# Copy only installed packages from builder
COPY --from=builder /install /usr/local

# Copy application code and Alembic migrations
COPY agenttel_server/ agenttel_server/
COPY alembic.ini alembic.ini
COPY alembic/ alembic/
# Admin/maintenance scripts — run via `python3 -m scripts.<name>` inside the container.
COPY scripts/ scripts/

# Create data directory with proper permissions
RUN mkdir -p /app/data && chown -R agenttel:agenttel /app

# The metrics tmpfs (compose). Made here, as the first start would make it root's 755 and every
# start after that gives the tmpfs that mode, which this user can't write to.
RUN install -d -m 1777 /tmp/prometheus

# `agenttel <command>` inside the container, e.g. `agenttel reset-password admin`.
RUN printf '#!/bin/sh\ncd /app && exec python3 -m agenttel_server.cli "$@"\n' > /usr/local/bin/agenttel \
    && chmod 755 /usr/local/bin/agenttel

# Install curl for health check
RUN apt-get update && apt-get install -y --no-install-recommends curl && rm -rf /var/lib/apt/lists/*

# Switch to non-root user
USER agenttel

# Health check
# PORT: 8000 for the backend (api, worker), 4318 for the ingest role (OTLP/HTTP's default).
ENV PORT=8000

# /health/live: whether the process serves. A platform that restarts unhealthy containers would
# otherwise restart it for a database or Redis outage, which a restart can't end. Compose checks /health.
HEALTHCHECK --interval=15s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -f http://localhost:${PORT}/health/live || exit 1

EXPOSE 8000 4318

# One worker: each worker runs every agent until agent runs are queued. The
# ingest role scales freely (compose runs it with 2).
ENV UVICORN_WORKERS=1

CMD ["sh", "-c", "exec python3 -m uvicorn agenttel_server.main:app --host 0.0.0.0 --port ${PORT} --workers ${UVICORN_WORKERS} --timeout-keep-alive 30"]
