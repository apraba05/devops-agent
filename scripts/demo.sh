#!/usr/bin/env bash
# DevOps Agent local demo — mock AWS + optional mock LLM (no API key required).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

export MOCK_AWS="${MOCK_AWS:-true}"
export LLM_PROVIDER="${LLM_PROVIDER:-mock}"
export DATABASE_URL="${DATABASE_URL:-sqlite+aiosqlite:///:memory:}"
export PROMETHEUS_PORT="${PROMETHEUS_PORT:-0}"

API_URL="${API_URL:-http://localhost:8000}"

echo "==> DevOps Agent demo (MOCK_AWS=$MOCK_AWS, LLM_PROVIDER=$LLM_PROVIDER)"
echo "    API: $API_URL"
echo ""

if ! curl -sf "$API_URL/health" >/dev/null 2>&1; then
  echo "Start the API first, e.g.:"
  echo "  poetry run uvicorn interfaces.api.main:app --port 8000"
  exit 1
fi

echo "==> Health"
curl -s "$API_URL/health" | head -c 500
echo -e "\n"

echo "==> Chat: observe logs"
curl -s -X POST "$API_URL/api/chat" \
  -H "Content-Type: application/json" \
  -d '{
    "message": "Show errors in api logs from the last hour",
    "session_id": "demo-script",
    "user_id": "demo@DevOps Agent.local"
  }' | head -c 2000
echo -e "\n"

echo "==> Chat: pipeline status"
curl -s -X POST "$API_URL/api/chat" \
  -H "Content-Type: application/json" \
  -d '{
    "message": "What is the CI/CD pipeline status for org/api?",
    "session_id": "demo-script",
    "user_id": "demo@DevOps Agent.local"
  }' | head -c 2000
echo -e "\n"

echo "Demo complete."
