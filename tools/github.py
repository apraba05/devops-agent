"""GitHub Actions wrapper via PyGithub (async facade with structlog)."""

from __future__ import annotations

import asyncio
import io
import os
import zipfile
from datetime import datetime, timezone
from typing import Any

import structlog
from github import Auth, Github
from github.WorkflowRun import WorkflowRun as GhWorkflowRun
from pydantic import BaseModel

logger = structlog.get_logger(__name__)

DEFAULT_TIMEOUT_SECONDS = float(os.environ.get("GITHUB_TIMEOUT_SECONDS", "60"))


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------


class WorkflowResource(BaseModel):
    id: int | str
    name: str
    status: str
    conclusion: str | None = None
    created_at: datetime
    duration_seconds: float | None = None
    url: str


class WorkflowSummary(WorkflowResource):
    path: str | None = None
    state: str | None = None


class WorkflowRun(WorkflowResource):
    workflow_id: int | str | None = None
    head_branch: str | None = None
    head_sha: str | None = None


class RunStatus(WorkflowResource):
    run_number: int | None = None
    event: str | None = None


class RepoAnalysis(BaseModel):
    """Repository signals used for CI/CD workflow suggestions."""

    repo: str
    default_branch: str
    languages: dict[str, int] = {}
    primary_language: str | None = None
    has_dockerfile: bool = False
    has_pyproject: bool = False
    has_requirements: bool = False
    has_package_json: bool = False
    has_go_mod: bool = False
    has_terraform: bool = False
    has_ecs_task_definition: bool = False
    workflow_paths: list[str] = []


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _token() -> str:
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if not token:
        raise RuntimeError("GITHUB_TOKEN environment variable is not set")
    return token


def _github() -> Github:
    return Github(auth=Auth.Token(_token()), per_page=100)


def _parse_repo(repo: str) -> str:
    if "/" not in repo:
        raise ValueError(f"repo must be 'owner/name', got: {repo!r}")
    return repo


def _as_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _duration_seconds(
    created: datetime | None, updated: datetime | None
) -> float | None:
    if not created or not updated:
        return None
    return (_as_utc(updated) - _as_utc(created)).total_seconds()


def _workflow_summary(wf: Any) -> WorkflowSummary:
    created = _as_utc(getattr(wf, "created_at", None) or datetime.now(timezone.utc))
    return WorkflowSummary(
        id=wf.id,
        name=wf.name,
        status=getattr(wf, "state", "unknown") or "unknown",
        conclusion=None,
        created_at=created,
        duration_seconds=None,
        url=wf.html_url,
        path=getattr(wf, "path", None),
        state=getattr(wf, "state", None),
    )


def _workflow_run(run: GhWorkflowRun) -> WorkflowRun:
    created = _as_utc(run.created_at)
    updated = getattr(run, "updated_at", None)
    return WorkflowRun(
        id=run.id,
        name=run.name or "",
        status=run.status or "unknown",
        conclusion=run.conclusion,
        created_at=created,
        duration_seconds=_duration_seconds(run.created_at, updated),
        url=run.html_url,
        workflow_id=getattr(run, "workflow_id", None),
        head_branch=run.head_branch,
        head_sha=run.head_sha,
    )


def _run_status(run: GhWorkflowRun) -> RunStatus:
    base = _workflow_run(run)
    return RunStatus(
        **base.model_dump(),
        run_number=run.run_number,
        event=run.event,
    )


async def _run_sync(func: Any, *args: Any, **kwargs: Any) -> Any:
    return await asyncio.wait_for(
        asyncio.to_thread(func, *args, **kwargs),
        timeout=DEFAULT_TIMEOUT_SECONDS,
    )


def _log_call(operation: str, **fields: Any) -> None:
    logger.info("github_call", operation=operation, **fields)


# ---------------------------------------------------------------------------
# Sync implementations (PyGithub)
# ---------------------------------------------------------------------------


def _list_workflows_sync(repo: str) -> list[WorkflowSummary]:
    gh = _github()
    repository = gh.get_repo(_parse_repo(repo))
    return [_workflow_summary(wf) for wf in repository.get_workflows()]


def _list_workflow_runs_sync(
    repo: str,
    workflow_id: int | str,
    status: str | None,
    limit: int,
) -> list[WorkflowRun]:
    gh = _github()
    repository = gh.get_repo(_parse_repo(repo))
    workflow = repository.get_workflow(int(workflow_id) if str(workflow_id).isdigit() else workflow_id)
    kwargs: dict[str, Any] = {}
    if status:
        kwargs["status"] = status
    runs = workflow.get_runs(**kwargs)[:limit]
    return [_workflow_run(r) for r in runs]


def _get_run_logs_sync(repo: str, run_id: int) -> str:
    gh = _github()
    repository = gh.get_repo(_parse_repo(repo))
    run = repository.get_workflow_run(run_id)
    archive = run.download_logs()
    if not archive:
        return ""

    parts: list[str] = []
    with zipfile.ZipFile(io.BytesIO(archive)) as zf:
        for name in sorted(zf.namelist()):
            if name.endswith("/"):
                continue
            raw = zf.read(name)
            parts.append(raw.decode("utf-8", errors="replace"))
    return "\n\n".join(parts)


def _trigger_workflow_sync(
    repo: str,
    workflow_id: int | str,
    ref: str,
    inputs: dict[str, str],
) -> WorkflowRun:
    gh = _github()
    repository = gh.get_repo(_parse_repo(repo))
    workflow = repository.get_workflow(int(workflow_id) if str(workflow_id).isdigit() else workflow_id)
    success = workflow.create_dispatch(ref, inputs=inputs or {})
    if not success:
        raise RuntimeError(f"Failed to trigger workflow {workflow_id} on {ref}")

    runs = workflow.get_runs(branch=ref)[:1]
    if runs:
        return _workflow_run(runs[0])

    now = datetime.now(timezone.utc)
    return WorkflowRun(
        id=0,
        name=workflow.name,
        status="queued",
        conclusion=None,
        created_at=now,
        duration_seconds=None,
        url=workflow.html_url,
        workflow_id=workflow.id,
    )


def _cancel_run_sync(repo: str, run_id: int) -> bool:
    gh = _github()
    repository = gh.get_repo(_parse_repo(repo))
    run = repository.get_workflow_run(run_id)
    return bool(run.cancel())


def _get_run_status_sync(repo: str, run_id: int) -> RunStatus:
    gh = _github()
    repository = gh.get_repo(_parse_repo(repo))
    run = repository.get_workflow_run(run_id)
    return _run_status(run)


def _path_exists(repository: Any, path: str) -> bool:
    try:
        repository.get_contents(path)
        return True
    except Exception:
        return False


def _repo_has_terraform(repository: Any) -> bool:
    if _path_exists(repository, "main.tf") or _path_exists(repository, "infra/main.tf"):
        return True
    try:
        for item in repository.get_contents(""):
            if getattr(item, "type", None) == "dir" and item.name in ("infra", "terraform"):
                return True
    except Exception:
        pass
    return False


def _analyze_repo_sync(repo: str) -> RepoAnalysis:
    gh = _github()
    repository = gh.get_repo(_parse_repo(repo))
    languages = repository.get_languages() or {}
    primary = max(languages, key=languages.get) if languages else None
    workflows = [wf.path for wf in repository.get_workflows()]

    return RepoAnalysis(
        repo=repo,
        default_branch=repository.default_branch or "main",
        languages=languages,
        primary_language=primary,
        has_dockerfile=_path_exists(repository, "Dockerfile"),
        has_pyproject=_path_exists(repository, "pyproject.toml"),
        has_requirements=_path_exists(repository, "requirements.txt"),
        has_package_json=_path_exists(repository, "package.json"),
        has_go_mod=_path_exists(repository, "go.mod"),
        has_terraform=_repo_has_terraform(repository),
        has_ecs_task_definition=_path_exists(repository, "task-definition.json"),
        workflow_paths=workflows,
    )


# ---------------------------------------------------------------------------
# Public async API
# ---------------------------------------------------------------------------


async def list_workflows(repo: str) -> list[WorkflowSummary]:
    _log_call("list_workflows", repo=repo)
    return await _run_sync(_list_workflows_sync, repo)


async def list_workflow_runs(
    repo: str,
    workflow_id: int | str,
    status: str | None = None,
    limit: int = 10,
) -> list[WorkflowRun]:
    _log_call(
        "list_workflow_runs",
        repo=repo,
        workflow_id=workflow_id,
        status=status,
        limit=limit,
    )
    return await _run_sync(_list_workflow_runs_sync, repo, workflow_id, status, limit)


async def get_run_logs(repo: str, run_id: int) -> str:
    _log_call("get_run_logs", repo=repo, run_id=run_id)
    return await _run_sync(_get_run_logs_sync, repo, run_id)


async def trigger_workflow(
    repo: str,
    workflow_id: int | str,
    ref: str,
    inputs: dict[str, str] | None = None,
) -> WorkflowRun:
    _log_call(
        "trigger_workflow",
        repo=repo,
        workflow_id=workflow_id,
        ref=ref,
        inputs=inputs or {},
    )
    return await _run_sync(
        _trigger_workflow_sync, repo, workflow_id, ref, inputs or {}
    )


async def cancel_run(repo: str, run_id: int) -> bool:
    _log_call("cancel_run", repo=repo, run_id=run_id)
    return await _run_sync(_cancel_run_sync, repo, run_id)


async def get_run_status(repo: str, run_id: int) -> RunStatus:
    _log_call("get_run_status", repo=repo, run_id=run_id)
    return await _run_sync(_get_run_status_sync, repo, run_id)


async def analyze_repository(repo: str) -> RepoAnalysis:
    _log_call("analyze_repository", repo=repo)
    return await _run_sync(_analyze_repo_sync, repo)


async def find_workflow_by_name(repo: str, workflow_name: str) -> WorkflowSummary | None:
    """Resolve a workflow by exact or case-insensitive substring match on name."""
    _log_call("find_workflow_by_name", repo=repo, workflow_name=workflow_name)
    target = workflow_name.strip().lower()
    if not target:
        return None
    workflows = await list_workflows(repo)
    for wf in workflows:
        if wf.name.lower() == target:
            return wf
    for wf in workflows:
        if target in wf.name.lower():
            return wf
    return None
