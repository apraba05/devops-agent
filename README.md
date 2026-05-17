# DevOps Agent

Production DevOps AI — logs, metrics, infrastructure, CI/CD, and incidents from plain English.

## For any user: 3 steps

```bash
poetry install
devops-agent configure    # only your xAI API key is required
devops-agent up            # starts database + API
devops-agent chat          # start talking
```

Get an xAI key at [console.x.ai](https://console.x.ai).

**Optional later:** AWS, Slack, GitHub, PagerDuty — the configure wizard lets you skip them.

Full guide: **[docs/QUICKSTART.md](docs/QUICKSTART.md)**

---

## What you need vs optional

| Credential | Required? | When |
|------------|-----------|------|
| **XAI_API_KEY** | **Yes** | Always — powers Grok AI |
| Postgres + Redis | Auto | Provided by `devops-agent up` / Docker |
| AWS | No | Set in configure, or `MOCK_AWS=true` |
| Slack | No | Team chat interface |
| GitHub | No | CI/CD agent |
| PagerDuty | No | Incident paging |

---

## Commands

| Command | Description |
|---------|-------------|
| `devops-agent configure` | Credential wizard (xAI required) |
| `devops-agent up` | Production Docker stack |
| `devops-agent doctor --live` | Verify config + test Grok API |
| `devops-agent chat` | Terminal chat |
| `devops-agent ask "…"` | One question |

---

## Architecture

```
You → devops-agent chat / Slack / API
         → Orchestrator (Grok)
         → IaC · CI/CD · Observability · Incident agents
         → AWS · Terraform · GitHub · Slack · PagerDuty
```

---

## Development

```bash
make install
make test
make lint
```

## License

Proprietary — all rights reserved.
