# DevOps Agent — production quick start

**One required credential:** your [xAI API key](https://console.x.ai) (Grok).

Everything else (AWS, Slack, GitHub, PagerDuty) is optional.

## Step 1 — Configure (2 minutes)

```bash
poetry install
poetry run devops-agent configure
```

The wizard asks for your **xAI API key** only. You can skip AWS/Slack/GitHub for now.

**Or non-interactive** (if the key is already in your shell):

```bash
export XAI_API_KEY=xai-your-key-here
poetry run devops-agent configure --non-interactive
```

Your key is stored only in `.env` on your machine (never committed to git).

## Step 2 — Start

```bash
poetry run devops-agent up
```

Starts Postgres, Redis, and the API in Docker. Runs migrations and seeds runbooks.

## Step 3 — Use DevOps Agent

```bash
poetry run devops-agent chat
```

Ask in plain English:

- `Show errors in api logs from the last hour`
- `What is the health of my API?`
- `List active alarms`

## Verify everything works

```bash
poetry run devops-agent doctor --live
```

Checks database, Redis, and makes a real Grok API call.

## One-shot question

```bash
poetry run devops-agent ask "Summarize our deployment health"
```

## Add AWS later (optional)

```bash
poetry run devops-agent configure
# Choose "Connect real AWS" when prompted
# Or set MOCK_AWS=false and add AWS_* keys to .env
```

## Add Slack later (optional)

1. Create a Slack app with **Socket Mode**.
2. Run `devops-agent configure` and enter bot tokens.
3. Run the Slack bot: `poetry run devops-agent-slack` (see [TUTORIAL.md](TUTORIAL.md)).

## Command reference

| Command | Purpose |
|---------|---------|
| `devops-agent configure` | Set credentials (xAI required) |
| `devops-agent up` | Start full stack in Docker |
| `devops-agent doctor` | Health check |
| `devops-agent chat` | Interactive terminal |
| `devops-agent ask "…"` | Single question |
| `devops-agent start` | API only (no Docker) |

## Stop

```bash
docker compose down
```
