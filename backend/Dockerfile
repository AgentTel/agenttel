# Build stage: install deps in a separate layer for caching
FROM python:3.12-slim AS builder

WORKDIR /build
COPY requirements.txt .
RUN pip install --no-cache-dir --prefix=/install -r requirements.txt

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

# `agenttel <command>` inside the container, e.g. `agenttel reset-password admin`.
RUN printf '#!/bin/sh\ncd /app && exec python3 -m agenttel_server.cli "$@"\n' > /usr/local/bin/agenttel \
    && chmod 755 /usr/local/bin/agenttel

# Install curl for health check
RUN apt-get update && apt-get install -y --no-install-recommends curl && rm -rf /var/lib/apt/lists/*

# Switch to non-root user
USER agenttel

# Health check
HEALTHCHECK --interval=15s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -f http://localhost:8000/health || exit 1

EXPOSE 8000

# Configurable workers
ENV UVICORN_WORKERS=2

# Use uvicorn with multiple workers for production
CMD ["sh", "-c", "python3 -m uvicorn agenttel_server.main:app --host 0.0.0.0 --port 8000 --workers ${UVICORN_WORKERS} --timeout-keep-alive 30"]
