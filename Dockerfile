# syntax=docker/dockerfile:1

FROM golang:1.26-bookworm AS go-builder
ENV GOTOOLCHAIN=local
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download
COPY cmd ./cmd
COPY internal ./internal
RUN CGO_ENABLED=0 GOOS=linux go build -trimpath -ldflags="-s -w" -o /out/studio ./cmd/studio

FROM python:3.12-slim-bookworm AS runtime
COPY --from=ghcr.io/astral-sh/uv:0.14.0 /uv /uvx /usr/local/bin/

RUN apt-get update \
    && apt-get install -y --no-install-recommends tesseract-ocr \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 10001 studio \
    && mkdir -p /app /data /data/secrets /data/notebooks \
    && chown -R studio:studio /app /data \
    && chmod 0700 /data /data/secrets /data/notebooks

WORKDIR /app
COPY --chown=studio:studio worker/pyproject.toml ./worker/
COPY --chown=studio:studio worker/studio_worker ./worker/studio_worker
COPY --chown=studio:studio seed ./seed
COPY --from=go-builder --chown=studio:studio /out/studio /app/studio

USER studio
RUN cd /app/worker && uv sync --no-dev --compile-bytecode

# Safe loopback defaults: direct `docker run` stays bound to container loopback.
# Set STUDIO_HOST=0.0.0.0 and STUDIO_ALLOW_NON_LOOPBACK=1 only when publishing
# the host port strictly to 127.0.0.1 (as in docker-compose.yml and Makefile).
ENV STUDIO_HOST=127.0.0.1 \
    STUDIO_PORT=3000 \
    STUDIO_ALLOW_NON_LOOPBACK=0 \
    STUDIO_DATA_DIR=/data \
    STUDIO_SECRETS_DIR=/data/secrets \
    STUDIO_WORKER_DIR=/app/worker \
    STUDIO_SEED_DIR=/app/seed

EXPOSE 3000

HEALTHCHECK --interval=10s --timeout=3s --start-period=10s --retries=5 \
    CMD /app/worker/.venv/bin/python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:3000/health')"

ENTRYPOINT ["/app/studio"]
