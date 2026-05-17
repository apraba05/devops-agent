"""GitHub Actions workflow generation via LLM."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

import structlog
import yaml
from pydantic import BaseModel, Field

from orchestrator.llm import LLMClient, get_llm_client

from tools.github import RepoAnalysis, analyze_repository

logger = structlog.get_logger(__name__)

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
TEMPLATE_KEYS = ("python_ci", "docker_build_push", "ecs_deploy", "terraform_plan_apply")

SYSTEM_PROMPT = (
    "Generate production-quality GitHub Actions workflows. Always: pin all actions to a "
    "specific SHA (not a tag), use OIDC for AWS auth (not static credentials), add "
    "concurrency groups to cancel stale runs, include a manual approval step for "
    "production deployments using environment protection rules, add a workflow dispatch "
    "trigger for manual runs. Output only valid YAML."
)

WORKFLOW_FILE_COMMENT = re.compile(
    r"^#\s*workflow-file:\s*(?P<filename>[\w./-]+\.ya?ml)\s*$",
    re.IGNORECASE | re.MULTILINE,
)
DEFAULT_FILENAME = "ci.yml"


class WorkflowYAML(BaseModel):
    filename: str
    content: str
    valid: bool


class WorkflowSuggestion(BaseModel):
    id: str
    name: str
    description: str
    filename: str
    reason: str


class WorkflowSuggestions(BaseModel):
    repo: str
    detected: dict[str, Any] = Field(default_factory=dict)
    existing_workflows: list[str] = Field(default_factory=list)
    suggestions: list[WorkflowSuggestion] = Field(default_factory=list)


def load_reference_templates() -> dict[str, str]:
    """Load built-in reference workflow templates keyed by name."""
    templates: dict[str, str] = {}
    for key in TEMPLATE_KEYS:
        path = TEMPLATES_DIR / f"{key}.yml"
        if path.is_file():
            templates[key] = path.read_text(encoding="utf-8")
    return templates


def validate_workflow_yaml(content: str) -> bool:
    try:
        parsed = yaml.safe_load(content)
    except yaml.YAMLError:
        return False
    return isinstance(parsed, dict) and bool(parsed)


def _strip_markdown_fences(text: str) -> str:
    stripped = text.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        return "\n".join(lines).strip()
    return stripped


def parse_workflow_response(raw: str, default_filename: str = DEFAULT_FILENAME) -> tuple[str, str]:
    """Extract filename and YAML body from Claude output."""
    body = _strip_markdown_fences(raw)
    filename = default_filename

    match = WORKFLOW_FILE_COMMENT.search(body)
    if match:
        filename = Path(match.group("filename")).name
        body = WORKFLOW_FILE_COMMENT.sub("", body, count=1).lstrip("\n")

    return filename, body.strip()


def _build_generation_prompt(
    description: str,
    repo_context: dict[str, Any],
    templates: dict[str, str],
) -> str:
    template_blocks = "\n\n".join(
        f"### Reference template: {name}\n```yaml\n{content.strip()}\n```"
        for name, content in templates.items()
    )
    return (
        f"Generate a complete GitHub Actions workflow for:\n{description}\n\n"
        f"Repository context (JSON):\n{repo_context}\n\n"
        "Use the reference templates below for structure and best practices. "
        "Adapt paths, secrets, and resource names to the repository context.\n\n"
        f"{template_blocks}\n\n"
        "Output requirements:\n"
        "- First line MUST be a comment: # workflow-file: <name>.yml\n"
        "- Follow with the complete workflow YAML only (no markdown fences).\n"
        "- File path target: .github/workflows/<name>.yml\n"
    )


def _workflow_path_matches(workflow_paths: list[str], *needles: str) -> bool:
    lowered = [p.lower() for p in workflow_paths]
    return any(any(n in p for n in needles) for p in lowered)


def _suggest_from_analysis(analysis: RepoAnalysis) -> list[WorkflowSuggestion]:
    suggestions: list[WorkflowSuggestion] = []
    paths = analysis.workflow_paths
    is_python = (
        analysis.primary_language == "Python"
        or analysis.has_pyproject
        or analysis.has_requirements
    )

    if is_python and not _workflow_path_matches(paths, "python", "pytest", "ci.yml", "test"):
        suggestions.append(
            WorkflowSuggestion(
                id="python_ci",
                name="Python CI",
                description="Matrix tests, coverage reporting, and static type checks.",
                filename="python-ci.yml",
                reason="Python project detected without an existing test workflow.",
            )
        )

    if analysis.has_dockerfile and not _workflow_path_matches(
        paths, "docker", "ecr", "build-push"
    ):
        suggestions.append(
            WorkflowSuggestion(
                id="docker_build_push",
                name="Docker Build and Push",
                description="Build container images with GHA cache and push to Amazon ECR via OIDC.",
                filename="docker-build-push.yml",
                reason="Dockerfile present without a container build workflow.",
            )
        )

    if (
        analysis.has_ecs_task_definition or analysis.has_dockerfile
    ) and not _workflow_path_matches(paths, "ecs", "deploy", "codedeploy"):
        suggestions.append(
            WorkflowSuggestion(
                id="ecs_deploy",
                name="ECS Deploy",
                description="Blue/green ECS deployment with CodeDeploy and production environment gate.",
                filename="ecs-deploy.yml",
                reason="Container deployment signals detected without an ECS deploy workflow.",
            )
        )

    if analysis.has_terraform and not _workflow_path_matches(
        paths, "terraform", "tf-plan", "tf-apply"
    ):
        suggestions.append(
            WorkflowSuggestion(
                id="terraform_plan_apply",
                name="Terraform Plan and Apply",
                description="Plan on pull requests; apply on main with production approval.",
                filename="terraform.yml",
                reason="Terraform files detected without infrastructure automation.",
            )
        )

    return suggestions


class WorkflowGenerator:
    """Generates and proposes GitHub Actions workflows using the configured LLM."""

    def __init__(
        self,
        llm_client: LLMClient | None = None,
    ) -> None:
        self._client = llm_client or get_llm_client()

    def load_templates(self) -> dict[str, str]:
        return load_reference_templates()

    async def generate_workflow(
        self,
        description: str,
        repo_context: dict[str, Any],
    ) -> WorkflowYAML:
        templates = self.load_templates()
        user_prompt = _build_generation_prompt(description, repo_context, templates)

        logger.info(
            "workflow_generate_start",
            description=description[:120],
            template_keys=list(templates.keys()),
        )

        response = await self._client.complete(
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": user_prompt}],
            max_tokens=8192,
            agent="cicd_generator",
        )
        raw = response.text
        filename, content = parse_workflow_response(raw)
        valid = validate_workflow_yaml(content)

        if not valid:
            logger.warning("workflow_yaml_invalid", filename=filename)

        return WorkflowYAML(filename=filename, content=content, valid=valid)

    async def propose_workflow(self, repo: str) -> WorkflowSuggestions:
        analysis = await analyze_repository(repo)
        suggestions = _suggest_from_analysis(analysis)

        detected = {
            "primary_language": analysis.primary_language,
            "languages": analysis.languages,
            "default_branch": analysis.default_branch,
            "has_dockerfile": analysis.has_dockerfile,
            "has_pyproject": analysis.has_pyproject,
            "has_requirements": analysis.has_requirements,
            "has_package_json": analysis.has_package_json,
            "has_go_mod": analysis.has_go_mod,
            "has_terraform": analysis.has_terraform,
            "has_ecs_task_definition": analysis.has_ecs_task_definition,
        }

        return WorkflowSuggestions(
            repo=repo,
            detected=detected,
            existing_workflows=analysis.workflow_paths,
            suggestions=suggestions,
        )
