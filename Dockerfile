# syntax=docker/dockerfile:1

FROM python:3.11-slim AS builder

WORKDIR /build

RUN pip install --no-cache-dir poetry==1.8.5 \
    && poetry config virtualenvs.create false

COPY pyproject.toml poetry.lock* ./

RUN poetry install --no-interaction --no-ansi --no-root --only main 2>/dev/null \
    || poetry install --no-interaction --no-ansi --no-root --only main

FROM python:3.11-slim AS runtime

RUN groupadd --gid 1000 devops-agent \
    && useradd --uid 1000 --gid devops-agent --shell /bin/bash --create-home opsagent

WORKDIR /app

COPY --from=builder /usr/local/lib/python3.11/site-packages /usr/local/lib/python3.11/site-packages
COPY --from=builder /usr/local/bin /usr/local/bin

COPY pyproject.toml ./
COPY orchestrator/ ./orchestrator/
COPY agents/ ./agents/
COPY tools/ ./tools/
COPY interfaces/ ./interfaces/
COPY db/ ./db/
COPY observability/ ./observability/

RUN chown -R devops-agent:opsagent /app

USER opsagent

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health')" || exit 1

CMD ["uvicorn", "interfaces.api.app:app", "--host", "0.0.0.0", "--port", "8000"]
