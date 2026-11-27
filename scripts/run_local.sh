#!/usr/bin/env bash
# One-command local start: installs uv if needed, prepares .env, syncs deps, runs the server.
set -euo pipefail

cd "$(dirname "$0")/.."

if ! command -v uv >/dev/null 2>&1; then
  echo "uv not found, installing with the official installer..."
  curl -LsSf https://astral.sh/uv/install.sh | sh
  # The installer puts uv here; the current shell's PATH does not know yet.
  export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
fi

if [ ! -f .env ]; then
  cp .env.example .env
  echo "Created .env from .env.example (no keys needed: the rules agent runs the demo)."
fi

uv sync

# google-genai obeys this variable; a laptop that routes Gemini through a company proxy would send
# the demo's AI Studio key there and fail, so the demo always talks to Google directly.
unset GOOGLE_GEMINI_BASE_URL
# The app never overrides a variable the shell already has, so a GEMINI_API_KEY exported for some
# other tool would silently replace the one in .env. The key written for this demo wins.
if grep -qE '^GEMINI_API_KEY=.+' .env; then
  unset GEMINI_API_KEY
fi

# The port the server listens on is the one the app is told about: a shell PORT wins, then PORT in .env.
if [ -z "${PORT:-}" ]; then
  PORT="$(grep -E '^PORT=' .env | tail -1 | cut -d= -f2- | tr -d "\"' \r" || true)"
fi
export PORT="${PORT:-8000}"
echo
echo "nomad-mcp starting at http://localhost:${PORT}"
echo "Voice needs Chrome or Edge (Web Speech API, which needs internet). Firefox: use the text box."
echo

# --no-access-log: request lines would put session credentials into the logs.
exec uv run uvicorn nomad_mcp.app:app --host 127.0.0.1 --port "${PORT}" --no-access-log
