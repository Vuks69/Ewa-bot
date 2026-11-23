# syntax=docker/dockerfile:1

# ---- build stage: resolve dependencies with uv ----
FROM ghcr.io/astral-sh/uv:0.13.7 AS builder

# select the pinned interpreter (also driven by .python-version)
RUN uv python install 3.14

WORKDIR /app

# copy manifests first for layer caching
COPY pyproject.toml .python-version uv.lock ./

# resolve dependencies into /app/.venv using the committed lock
RUN uv sync --no-cache --frozen

# copy the rest of the app and re-sync with source in place (still frozen)
COPY . .
RUN uv sync --frozen

# ---- runtime stage ----
FROM python:3.14-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TELEMETRY_ENABLED=false \
    DATA_DIR=/app/data

# bring the resolved venv from the builder
COPY --from=builder /app/.venv /app/.venv

# project metadata + source (waits on .dockerignore to stay lean)
COPY --from=builder /app/pyproject.toml ./pyproject.toml
COPY --from=builder /app/ewa_bot ./ewa_bot

ENV PATH="/app/.venv/bin:$PATH"
WORKDIR /app

# config (per-guild JSON) and telemetry live here, mounted at runtime, never baked in.
RUN mkdir -p /app/data
VOLUME ["/app/data"]

EXPOSE 8080
CMD ["python", "-m", "ewa_bot.main"]
