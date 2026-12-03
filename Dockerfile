FROM node:22-alpine AS globe
WORKDIR /build/frontend/globe
COPY frontend/globe/package*.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/globe/ ./
RUN npm run build

FROM python:3.12-slim

# uv is copied from the official image so the build needs no network installer step.
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

WORKDIR /app

# The project is installed as a package, so hatchling needs README.md and src/ before the sync.
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
COPY --from=globe /build/src/nomad_mcp/voice/static/globe.js ./src/nomad_mcp/voice/static/globe.js
RUN uv sync --frozen --no-dev

# Hugging Face Spaces runs containers as uid 1000 and only /data-like paths are writable.
RUN useradd --create-home --uid 1000 nomad && chown -R nomad:nomad /app
USER nomad

# Render and Cloud Run inject PORT; Hugging Face Docker Spaces expect 7860.
ENV PORT=8000 \
    DATABASE_PATH=/app/nomad.db \
    PATH="/app/.venv/bin:$PATH"
EXPOSE 8000 7860

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('PORT','8000'), timeout=4)"

CMD ["sh", "-c", "uv run --no-sync uvicorn nomad_mcp.app:app --host 0.0.0.0 --port ${PORT:-8000} --no-access-log"]
