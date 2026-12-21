# Only the uv binary is used from this one.
FROM ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f AS uv

# Pinned by digest as well as tag, so a rebuild can't pick up a re-pushed tag
# unannounced. Dependabot's docker ecosystem bumps tag and digest together.
FROM python:3.15-slim@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e

WORKDIR /app

# Install system dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Install the locked Python dependencies: --frozen takes uv.lock as it is, and
# uv checks every download against the hashes in it. Copied alone first so a
# code change doesn't bust this layer. The environment lives outside /app.
ENV UV_PROJECT_ENVIRONMENT=/opt/venv UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy UV_COMPILE_BYTECODE=1
COPY pyproject.toml uv.lock VERSION ./
RUN --mount=from=uv,source=/uv,target=/usr/local/bin/uv uv sync --frozen --no-cache
ENV PATH="/opt/venv/bin:$PATH"

# Copy application code
COPY . .

# Which commit this image is, reported by /api/health. CI passes the SHA, and a
# local build leaves "unknown". Set late so it doesn't bust the layer cache.
ARG GIT_SHA=unknown
ENV GIT_SHA=$GIT_SHA

# Create data directory for SQLite
RUN mkdir -p /app/data

# Ensure the entrypoint and healthcheck are executable regardless of the
# host's file mode
RUN chmod +x /app/entrypoint.sh /app/healthcheck.sh

# Create non-root user for security
RUN useradd --create-home --shell /bin/bash appuser \
    && chown -R appuser:appuser /app
USER appuser

EXPOSE 8000

# Health check — healthcheck.sh probes https when certs are mounted, http
# otherwise, matching what entrypoint.sh serves (issue #177)
HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
    CMD /app/healthcheck.sh || exit 1

# Apply migrations, then serve (HTTPS if certs are mounted)
CMD ["/app/entrypoint.sh"]
