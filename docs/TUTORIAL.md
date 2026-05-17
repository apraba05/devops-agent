# DevOps Agent Tutorial

This guide walks through running DevOps Agent locally with **xAI Grok** as the default LLM, using mock AWS for a safe demo.

## Prerequisites

- Python 3.11+ and [Poetry](https://python-poetry.org/)
- Docker and Docker Compose
- **xAI API key** ([console.x.ai](https://console.x.ai)) for real LLM calls, or `LLM_PROVIDER=mock` for offline demo
- Optional: Slack app tokens, GitHub token, PagerDuty key (only needed for those integrations)

## Quick start

```bash
make install
cp .env.example .env
# Edit .env: set XAI_API_KEY, or LLM_PROVIDER=mock for local demo
docker compose up -d postgres redis
make migrate
make seed-runbooks
```

Start the API:

```bash
poetry run devops-agent-api
# or: poetry run uvicorn interfaces.api.main:app --reload --port 8000
```

Verify health:

```bash
curl http://localhost:8000/health
```

## LLM configuration

| Variable | Default | Description |
|----------|---------|-------------|
| `LLM_PROVIDER` | `grok` | `grok`, `anthropic`, or `mock` |
| `XAI_API_KEY` | — | xAI API key (or use `GROK_API_KEY`) |
| `GROK_MODEL` | `grok-4.20-0309-non-reasoning` | Fast Grok model with tool/function calling |
| `ANTHROPIC_API_KEY` | — | Required when `LLM_PROVIDER=anthropic` |

**Model choice:** DevOps Agent defaults to `grok-4.20-0309-non-reasoning` — xAI’s latency-optimized model with full tool-calling support, ideal for multi-step agent loops. Use `grok-4.3` via `GROK_MODEL` when you need maximum reasoning quality.

## Mock AWS demo (no cloud account)

```bash
export MOCK_AWS=true
export LLM_PROVIDER=mock   # or set XAI_API_KEY for real Grok responses
./scripts/demo.sh
```

## Example flows

### REST API — chat

```bash
curl -s -X POST http://localhost:8000/api/chat \
  -H "Content-Type: application/json" \
  -d '{
    "message": "Show errors in api logs from the last hour",
    "session_id": "demo-1",
    "user_id": "dev@example.com"
  }' | jq
```

### Slack

Mention the bot in a channel where it is installed:

```text
@DevOps Agent show errors in api logs last hour
@DevOps Agent what is the CPU on devops-agent-api?
@DevOps Agent detect infrastructure drift in staging
```

### Slash commands (when Slack app is configured)

```text
/ops status api
/ops drift
/ops deploy staging
```

## Architecture

```mermaid
flowchart TB
  subgraph interfaces [Interfaces]
    API[FastAPI]
    Slack[Slack Bot]
    GHA[GitHub Action]
  end
  Orch[Orchestrator]
  LLM[Grok / xAI API]
  subgraph agents [Agents]
    IaC[IaC]
    CICD[CI/CD]
    Obs[Observability]
    Inc[Incident]
  end
  API --> Orch
  Slack --> Orch
  GHA --> Orch
  Orch --> LLM
  Orch --> IaC
  Orch --> CICD
  Orch --> Obs
  Orch --> Inc
```

## Observability

Prometheus metrics (port `9090` by default):

- `devops_agent_llm_api_calls_total{provider, model, agent_type}`
- `devops_agent_llm_tokens_used_total{provider, token_type, agent_type}`

Structured logs include `llm_usage` events with provider and token counts.

## Troubleshooting

| Issue | Fix |
|-------|-----|
| `XAI_API_KEY is required` | Set `XAI_API_KEY` in `.env` or use `LLM_PROVIDER=mock` |
| Rate limits | Increase `LLM_MAX_RETRIES` or reduce concurrent agents |
| Empty tool results | Ensure `MOCK_AWS=true` for local AWS-free testing |

## Next steps

- Point `DATABASE_URL` and `REDIS_URL` at production services
- Configure real AWS credentials and set `MOCK_AWS=false`
- Install the Slack app and set `SLACK_BOT_TOKEN` / `SLACK_APP_TOKEN`
