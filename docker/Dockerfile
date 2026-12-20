# Build with docker/ as the only context. No application source or credentials.
FROM python:3.12-slim AS worker
COPY worker.txt /opt/worker.txt
RUN apt-get update && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir --only-binary=:all: --require-hashes -r /opt/worker.txt
WORKDIR /work
USER 1000:1000

FROM node:22-bookworm-slim AS agents
ARG CODEX_VERSION
RUN test -n "$CODEX_VERSION" \
    && apt-get update && apt-get install -y --no-install-recommends git python3 bubblewrap \
    && rm -rf /var/lib/apt/lists/* \
    && npm install -g "@openai/codex@${CODEX_VERSION}" \
    && npm cache clean --force
WORKDIR /work
USER 1000:1000
