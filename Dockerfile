# syntax=docker/dockerfile:1
# Python app + Node 22 for Obsidian Headless (`ob`), the official headless Obsidian Sync client.
ARG PYTHON_IMAGE=python:3.12-slim-bookworm
ARG NODE_IMAGE=node:22-bookworm-slim

FROM ${NODE_IMAGE} AS node

FROM ${PYTHON_IMAGE}
ARG OBSIDIAN_HEADLESS_VERSION=0.0.14

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# Node runtime (just node + npm) copied from the official image.
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s /usr/local/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && apt-get update && apt-get install -y --no-install-recommends tini ca-certificates \
 && rm -rf /var/lib/apt/lists/* \
 && npm install -g "obsidian-headless@${OBSIDIAN_HEADLESS_VERSION}" \
 && npm cache clean --force \
 && ob --help > /dev/null

RUN useradd --create-home --uid 1000 app
WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install .

USER app
ENV VAULT_DIR=/home/app/vault \
    OB_STATE_DIR=/home/app/ob-state \
    OAUTH_STORAGE_DIR=/mnt/oauth \
    PORT=8000
EXPOSE 8000
# tini forwards SIGTERM to the Python server, which waits for pending uploads before exiting.
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["obsidian-mcp"]
