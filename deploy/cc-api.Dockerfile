# Command Center image: cc-api (FastAPI) serving the built cc-web.
# Build from the repo root:  docker build -f deploy/cc-api.Dockerfile -t remote-deploy-cc .

FROM docker.io/library/node:22-bookworm-slim AS web
WORKDIR /src/web/cc-web
COPY web/cc-web/package.json web/cc-web/package-lock.json ./
RUN npm ci
COPY web/cc-web/ ./
# vite writes to ../../packages/cc-api/src/cc_api/static
RUN mkdir -p /src/packages/cc-api/src/cc_api && npm run build

FROM ghcr.io/astral-sh/uv:0.12-python3.12-bookworm-slim AS app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY packages/shared packages/shared
COPY packages/cc-api packages/cc-api
# The workspace lists every package; boxd's metadata is needed to resolve the lock.
COPY packages/boxd/pyproject.toml packages/boxd/pyproject.toml
RUN mkdir -p packages/boxd/src/boxd && touch packages/boxd/src/boxd/__init__.py \
 && uv sync --frozen --no-dev --package cc-api --no-editable
COPY --from=web /src/packages/cc-api/src/cc_api/static /app/static

FROM docker.io/library/python:3.12-slim-bookworm
RUN useradd --system --uid 10001 cc
COPY --from=app /app/.venv /app/.venv
COPY --from=app /app/static /app/static
ENV PATH=/app/.venv/bin:$PATH CC_STATIC_DIR=/app/static CC_HOST=0.0.0.0 CC_PORT=9000
USER cc
EXPOSE 9000
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:9000/healthz')"
CMD ["cc-api", "serve"]
