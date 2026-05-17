#!/usr/bin/env bash
# One-command production bootstrap for DevOps Agent.
set -euo pipefail
cd "$(dirname "$0")/.."

echo "==> Installing dependencies…"
poetry install

if [[ -z "${XAI_API_KEY:-}" && -z "${GROK_API_KEY:-}" ]]; then
  echo ""
  echo "Set your xAI key, then re-run:"
  echo "  export XAI_API_KEY=xai-..."
  echo "  ./scripts/bootstrap.sh"
  echo ""
  echo "Or run the interactive wizard:"
  echo "  poetry run devops-agent configure"
  exit 1
fi

export XAI_API_KEY="${XAI_API_KEY:-$GROK_API_KEY}"
poetry run devops-agent configure --non-interactive
poetry run devops-agent up
poetry run devops-agent doctor --live

echo ""
echo "Ready! Run:  poetry run devops-agent chat"
