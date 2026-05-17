.PHONY: install lint test test-coverage docker-build docker-up migrate seed-runbooks clean configure up chat doctor

POETRY ?= poetry
PYTHON ?= $(POETRY) run python

install:
	$(POETRY) install --with dev

configure:
	$(POETRY) run devops-agent configure

up:
	$(POETRY) run devops-agent up

doctor:
	$(POETRY) run devops-agent doctor --live

chat:
	$(POETRY) run devops-agent chat

setup: configure up

lint:
	$(POETRY) run ruff check orchestrator agents tools interfaces db observability tests
	$(POETRY) run ruff format --check orchestrator agents tools interfaces db observability tests
	$(POETRY) run mypy orchestrator agents tools interfaces db observability

test:
	$(POETRY) run pytest tests/ -v --tb=short

test-coverage:
	$(POETRY) run pytest tests/ \
		--cov=orchestrator --cov=agents --cov=tools --cov=interfaces --cov=db --cov=observability \
		--cov-report=term-missing --cov-report=xml --cov-fail-under=60

docker-build:
	docker build -t devops-agent:local .

docker-up:
	docker compose up -d --build

migrate:
	$(POETRY) run alembic upgrade head

seed-runbooks:
	$(PYTHON) scripts/seed_runbooks.py

clean:
	rm -rf .pytest_cache .coverage coverage.xml htmlcov .mypy_cache .ruff_cache
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
