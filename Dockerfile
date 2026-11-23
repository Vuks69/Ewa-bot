# syntax=docker/dockerfile:1

# python:3.14-slim provides the system interpreter (matches .python-version). uv is
# installed by copying its binary out of the distroless astral image rather than building
# inside that image — the distroless image is meant only to hand over the uv binaries.
FROM python:3.14-slim

COPY --from=ghcr.io/astral-sh/uv:0.13.7 /uv /uvx /bin/

# epilepsy-warning is installed from a pinned GitHub commit, so git is required at build
# time (python:3.14-slim does not ship it).
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    TELEMETRY_ENABLED=false \
    DATA_DIR=/app/data

WORKDIR /app

# Install dependencies from the committed lock first, so this layer caches across source
# changes (uv.lock + pyproject.toml rarely move). --no-install-project defers installing
# the app itself until its source is copied in below (see "Intermediate layers").
COPY pyproject.toml .python-version uv.lock ./
RUN uv sync --frozen --no-install-project

# Copy the project and install it into the environment (editable by default, fine here).
COPY . .
RUN uv sync --frozen

ENV PATH="/app/.venv/bin:$PATH"

# Per-guild config JSON + telemetry JSONL are mounted at runtime, never baked into a layer.
RUN mkdir -p /app/data
VOLUME ["/app/data"]

EXPOSE 8080
CMD ["python", "-m", "ewa_bot.main"]
