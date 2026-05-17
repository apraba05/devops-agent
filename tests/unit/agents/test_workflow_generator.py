"""Tests for CI/CD workflow generator (mocked Claude + GitHub)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import yaml

from agents.cicd.generator import (
    WorkflowGenerator,
    load_reference_templates,
    parse_workflow_response,
    validate_workflow_yaml,
)
from orchestrator.llm.types import CompletionResult
from tools.github import RepoAnalysis


SAMPLE_WORKFLOW = """\
# workflow-file: python-ci.yml
name: Python CI

on:
  push:
    branches: [main]
  workflow_dispatch:

concurrency:
  group: python-ci-${{ github.workflow }}-${{ github.ref }}
  cancel-in-progress: true

permissions:
  contents: read

jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@11bd71901bbe5b1630ceea73d27597364af6bea6
"""


@pytest.fixture
def generator() -> WorkflowGenerator:
    return WorkflowGenerator()


def test_load_reference_templates() -> None:
    templates = load_reference_templates()
    assert set(templates) >= {
        "python_ci",
        "docker_build_push",
        "ecs_deploy",
        "terraform_plan_apply",
    }
    assert "on:" in templates["python_ci"]


def test_parse_workflow_response_extracts_filename() -> None:
    filename, content = parse_workflow_response(SAMPLE_WORKFLOW)
    assert filename == "python-ci.yml"
    assert content.startswith("name: Python CI")
    assert "# workflow-file:" not in content


def test_validate_workflow_yaml() -> None:
    _, content = parse_workflow_response(SAMPLE_WORKFLOW)
    assert validate_workflow_yaml(content) is True
    assert validate_workflow_yaml("not: [valid") is False


@pytest.mark.asyncio
async def test_generate_workflow_calls_llm(generator: WorkflowGenerator) -> None:
    generator._client.complete = AsyncMock(
        return_value=CompletionResult(text=SAMPLE_WORKFLOW),
    )

    result = await generator.generate_workflow(
        "CI pipeline for Python FastAPI with tests",
        {"language": "python", "framework": "fastapi"},
    )

    assert result.filename == "python-ci.yml"
    assert result.valid is True
    assert "workflow_dispatch" in result.content
    generator._client.complete.assert_awaited_once()
    call_kwargs = generator._client.complete.await_args.kwargs
    assert "OIDC" in call_kwargs["system"]
    user_content = call_kwargs["messages"][0]["content"]
    assert "python_ci" in user_content
    yaml.safe_load(result.content)


@pytest.mark.asyncio
async def test_propose_workflow_python_repo(generator: WorkflowGenerator) -> None:
    analysis = RepoAnalysis(
        repo="acme/api",
        default_branch="main",
        languages={"Python": 12000},
        primary_language="Python",
        has_pyproject=True,
        workflow_paths=[],
    )

    with patch(
        "agents.cicd.generator.analyze_repository",
        new_callable=AsyncMock,
        return_value=analysis,
    ):
        suggestions = await generator.propose_workflow("acme/api")

    assert suggestions.repo == "acme/api"
    assert suggestions.detected["primary_language"] == "Python"
    ids = {s.id for s in suggestions.suggestions}
    assert "python_ci" in ids


@pytest.mark.asyncio
async def test_propose_workflow_skips_existing(generator: WorkflowGenerator) -> None:
    analysis = RepoAnalysis(
        repo="acme/api",
        default_branch="main",
        languages={"Python": 12000},
        primary_language="Python",
        has_pyproject=True,
        workflow_paths=[".github/workflows/python-ci.yml"],
    )

    with patch(
        "agents.cicd.generator.analyze_repository",
        new_callable=AsyncMock,
        return_value=analysis,
    ):
        suggestions = await generator.propose_workflow("acme/api")

    assert not any(s.id == "python_ci" for s in suggestions.suggestions)


@pytest.mark.asyncio
async def test_propose_workflow_terraform_and_docker(generator: WorkflowGenerator) -> None:
    analysis = RepoAnalysis(
        repo="acme/infra",
        default_branch="main",
        languages={"HCL": 5000},
        primary_language="HCL",
        has_dockerfile=True,
        has_terraform=True,
        workflow_paths=[],
    )

    with patch(
        "agents.cicd.generator.analyze_repository",
        new_callable=AsyncMock,
        return_value=analysis,
    ):
        suggestions = await generator.propose_workflow("acme/infra")

    ids = {s.id for s in suggestions.suggestions}
    assert "docker_build_push" in ids
    assert "terraform_plan_apply" in ids
