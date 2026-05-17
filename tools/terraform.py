"""Async Terraform CLI wrapper for DevOps Agent's IaC agent."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
import time
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any, TypeVar

import structlog
from pydantic import BaseModel, Field

logger = structlog.get_logger(__name__)

DEFAULT_TIMEOUT_SECONDS = float(os.environ.get("TERRAFORM_TIMEOUT_SECONDS", "600"))
TERRAFORM_BIN = os.environ.get("TERRAFORM_BIN", "terraform")


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------


class TerraformResult(BaseModel):
    success: bool
    stdout: str
    stderr: str
    duration_seconds: float


class ResourceChange(BaseModel):
    address: str
    resource_type: str
    name: str
    actions: list[str] = Field(default_factory=list)


class PlanResult(TerraformResult):
    add: list[ResourceChange] = Field(default_factory=list)
    change: list[ResourceChange] = Field(default_factory=list)
    destroy: list[ResourceChange] = Field(default_factory=list)
    estimated_cost: float | None = None


class ApplyResult(TerraformResult):
    resources_changed: list[ResourceChange] = Field(default_factory=list)


class DestroyResult(TerraformResult):
    destroyed: list[str] = Field(default_factory=list)


class StateResource(BaseModel):
    address: str
    resource_type: str
    name: str
    values: dict[str, Any] = Field(default_factory=dict)


class StateResult(TerraformResult):
    resources: list[StateResource] = Field(default_factory=list)


class ValidationDiagnostic(BaseModel):
    severity: str
    summary: str
    detail: str | None = None


class ValidationResult(TerraformResult):
    valid: bool = False
    diagnostics: list[ValidationDiagnostic] = Field(default_factory=list)


class DriftedResource(BaseModel):
    address: str
    resource_type: str
    name: str
    actions: list[str] = Field(default_factory=list)


class DriftResult(TerraformResult):
    has_drift: bool = False
    drifted_resources: list[DriftedResource] = Field(default_factory=list)


R = TypeVar("R", bound=TerraformResult)


# ---------------------------------------------------------------------------
# Subprocess helpers
# ---------------------------------------------------------------------------


def _log_command(command: list[str], working_dir: str) -> None:
    logger.info(
        "terraform_command",
        command=" ".join(command),
        working_dir=working_dir,
    )


def _log_completed(
    command: list[str],
    returncode: int,
    duration_seconds: float,
    *,
    success: bool,
) -> None:
    logger.info(
        "terraform_command_completed",
        command=" ".join(command),
        returncode=returncode,
        duration_seconds=round(duration_seconds, 3),
        success=success,
    )


async def stream_terraform_output(
    args: list[str],
    working_dir: str,
    *,
    timeout: float | None = None,
    env: dict[str, str] | None = None,
) -> AsyncGenerator[str, None]:
    """Stream combined stdout/stderr lines from a Terraform process."""
    command = [TERRAFORM_BIN, *args]
    _log_command(command, working_dir)
    started = time.monotonic()

    proc = await asyncio.create_subprocess_exec(
        *command,
        cwd=working_dir,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env={**os.environ, **(env or {})},
    )

    async for line in _stream_merged(proc, timeout, started, command):
        yield line


async def _stream_merged(
    proc: asyncio.subprocess.Process,
    timeout: float | None,
    started: float,
    command: list[str],
) -> AsyncGenerator[str, None]:
    assert proc.stdout is not None
    assert proc.stderr is not None

    queue: asyncio.Queue[str | None] = asyncio.Queue()

    async def _pump(stream: asyncio.StreamReader, label: str) -> None:
        while True:
            line = await stream.readline()
            if not line:
                await queue.put(None)
                return
            text = line.decode(errors="replace").rstrip("\n")
            logger.debug("terraform_output", stream=label, line=text)
            await queue.put(text)

    pump_tasks = [
        asyncio.create_task(_pump(proc.stdout, "stdout")),
        asyncio.create_task(_pump(proc.stderr, "stderr")),
    ]
    finished_streams = 0

    try:
        while finished_streams < 2:
            if timeout and (time.monotonic() - started) > timeout:
                proc.kill()
                raise TimeoutError(
                    f"terraform command exceeded {timeout}s timeout"
                )
            try:
                line = await asyncio.wait_for(queue.get(), timeout=1.0)
            except asyncio.TimeoutError:
                if proc.returncode is not None:
                    break
                continue
            if line is None:
                finished_streams += 1
            else:
                yield line
    finally:
        for task in pump_tasks:
            task.cancel()
        await proc.wait()
        elapsed = time.monotonic() - started
        _log_completed(
            command,
            proc.returncode or 0,
            elapsed,
            success=proc.returncode == 0,
        )


async def _run_terraform(
    args: list[str],
    working_dir: str,
    *,
    timeout: float | None = None,
    env: dict[str, str] | None = None,
) -> tuple[int, str, str, float]:
    """Run terraform and capture stdout/stderr."""
    command = [TERRAFORM_BIN, *args]
    _log_command(command, working_dir)
    started = time.monotonic()

    proc = await asyncio.create_subprocess_exec(
        *command,
        cwd=working_dir,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env={**os.environ, **(env or {})},
    )

    try:
        stdout_b, stderr_b = await asyncio.wait_for(
            proc.communicate(),
            timeout=timeout or DEFAULT_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        elapsed = time.monotonic() - started
        _log_completed(command, -1, elapsed, success=False)
        raise TimeoutError(
            f"terraform {' '.join(args)} exceeded {timeout or DEFAULT_TIMEOUT_SECONDS}s"
        ) from None

    elapsed = time.monotonic() - started
    stdout = stdout_b.decode(errors="replace")
    stderr = stderr_b.decode(errors="replace")
    returncode = proc.returncode or 0
    _log_completed(command, returncode, elapsed, success=returncode == 0)
    return returncode, stdout, stderr, elapsed


def _result(
    model: type[R],
    returncode: int,
    stdout: str,
    stderr: str,
    duration: float,
    **parsed: Any,
) -> R:
    return model(
        success=returncode == 0,
        stdout=stdout,
        stderr=stderr,
        duration_seconds=duration,
        **parsed,
    )


# ---------------------------------------------------------------------------
# JSON parsers
# ---------------------------------------------------------------------------


def _resource_change_from_plan(rc: dict[str, Any]) -> ResourceChange:
    change = rc.get("change", {})
    return ResourceChange(
        address=rc.get("address", ""),
        resource_type=rc.get("type", ""),
        name=rc.get("name", ""),
        actions=list(change.get("actions", [])),
    )


def _categorize_change(
    item: ResourceChange,
    adds: list[ResourceChange],
    changes: list[ResourceChange],
    destroys: list[ResourceChange],
) -> None:
    actions = set(item.actions)
    if not actions or actions == {"no-op"}:
        return
    if actions == {"create"}:
        adds.append(item)
    elif actions == {"delete"}:
        destroys.append(item)
    elif "delete" in actions and "create" in actions:
        changes.append(item)
    elif "update" in actions:
        changes.append(item)
    else:
        changes.append(item)


def _change_from_stream_event(obj: dict[str, Any]) -> ResourceChange | None:
    if obj.get("type") != "change":
        return None
    change = obj.get("change", {})
    resource = change.get("resource", {})
    action = change.get("action", "")
    if not action:
        return None
    return ResourceChange(
        address=resource.get("addr", ""),
        resource_type=resource.get("resource_type", ""),
        name=resource.get("resource_name", ""),
        actions=[action],
    )


def _parse_plan_json(stdout: str) -> tuple[list[ResourceChange], list[ResourceChange], list[ResourceChange], float | None]:
    adds: list[ResourceChange] = []
    changes: list[ResourceChange] = []
    destroys: list[ResourceChange] = []
    estimated_cost: float | None = None
    seen: set[str] = set()

    def _add(item: ResourceChange) -> None:
        if item.address in seen:
            return
        seen.add(item.address)
        _categorize_change(item, adds, changes, destroys)

    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue

        stream_item = _change_from_stream_event(obj)
        if stream_item:
            _add(stream_item)

        if "resource_changes" in obj:
            for rc in obj["resource_changes"]:
                _add(_resource_change_from_plan(rc))

        cost_meta = obj.get("cost_estimate") or obj.get("metadata", {}).get(
            "cost_estimate"
        )
        if isinstance(cost_meta, dict):
            raw = cost_meta.get("total_monthly_cost") or cost_meta.get("total")
            if raw is not None:
                estimated_cost = float(raw)

    if not seen:
        try:
            plan_data = json.loads(stdout)
            for rc in plan_data.get("resource_changes", []):
                _add(_resource_change_from_plan(rc))
        except json.JSONDecodeError:
            pass

    return adds, changes, destroys, estimated_cost


def _parse_apply_json(stdout: str) -> list[ResourceChange]:
    changed: list[ResourceChange] = []
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if obj.get("type") == "apply_complete":
            for hook in obj.get("hook", {}).get("resource_changes", []):
                changed.append(_resource_change_from_plan(hook))
        if "resource_changes" in obj:
            for rc in obj["resource_changes"]:
                item = _resource_change_from_plan(rc)
                if set(item.actions) != {"no-op"}:
                    changed.append(item)
    return changed


def _walk_state_resources(module: dict[str, Any], out: list[StateResource]) -> None:
    for resource in module.get("resources", []):
        if resource.get("mode") == "data":
            continue
        values = resource.get("values") or {}
        out.append(
            StateResource(
                address=resource.get("address", ""),
                resource_type=resource.get("type", ""),
                name=resource.get("name", ""),
                values=values if isinstance(values, dict) else {},
            )
        )
    for child in module.get("child_modules", []):
        _walk_state_resources(child, out)


def _parse_state_json(stdout: str) -> list[StateResource]:
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError:
        return []

    resources: list[StateResource] = []
    values = data.get("values") or data
    root = values.get("root_module", values)
    if isinstance(root, dict):
        _walk_state_resources(root, resources)
    return resources


def _parse_validate_json(stdout: str) -> tuple[bool, list[ValidationDiagnostic]]:
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError:
        return False, [
            ValidationDiagnostic(
                severity="error",
                summary="Failed to parse terraform validate output",
                detail=stdout[:500] or None,
            )
        ]

    diagnostics = [
        ValidationDiagnostic(
            severity=d.get("severity", "error"),
            summary=d.get("summary", ""),
            detail=d.get("detail"),
        )
        for d in data.get("diagnostics", [])
    ]
    return bool(data.get("valid", False)), diagnostics


def _plan_to_drift(resources: list[ResourceChange]) -> list[DriftedResource]:
    drifted: list[DriftedResource] = []
    for rc in resources:
        if set(rc.actions) == {"no-op"}:
            continue
        drifted.append(
            DriftedResource(
                address=rc.address,
                resource_type=rc.resource_type,
                name=rc.name,
                actions=rc.actions,
            )
        )
    return drifted


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


async def init(working_dir: str, *, timeout: float | None = None) -> TerraformResult:
    code, stdout, stderr, duration = await _run_terraform(
        ["init", "-input=false", "-no-color"],
        working_dir,
        timeout=timeout,
    )
    return _result(TerraformResult, code, stdout, stderr, duration)


async def plan(
    working_dir: str,
    var_file: str | None = None,
    vars: dict[str, str] | None = None,
    *,
    timeout: float | None = None,
) -> PlanResult:
    args = ["plan", "-input=false", "-no-color", "-json"]
    if var_file:
        args.extend(["-var-file", var_file])
    if vars:
        for key, value in vars.items():
            args.extend(["-var", f"{key}={value}"])

    code, stdout, stderr, duration = await _run_terraform(
        args, working_dir, timeout=timeout
    )
    adds, changes, destroys, cost = _parse_plan_json(stdout)
    return PlanResult(
        success=code == 0,
        stdout=stdout,
        stderr=stderr,
        duration_seconds=duration,
        add=adds,
        change=changes,
        destroy=destroys,
        estimated_cost=cost,
    )


async def apply(
    working_dir: str,
    auto_approve: bool = False,
    *,
    timeout: float | None = None,
) -> ApplyResult:
    args = ["apply", "-input=false", "-no-color", "-json"]
    if auto_approve:
        args.append("-auto-approve")

    stdout_lines: list[str] = []
    returncode = 0
    started = time.monotonic()

    command = [TERRAFORM_BIN, *args]
    _log_command(command, working_dir)

    proc = await asyncio.create_subprocess_exec(
        *command,
        cwd=working_dir,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=os.environ.copy(),
    )

    assert proc.stdout is not None
    assert proc.stderr is not None

    async def _collect_stream(stream: asyncio.StreamReader, buf: list[str]) -> None:
        while True:
            chunk = await stream.read(4096)
            if not chunk:
                break
            text = chunk.decode(errors="replace")
            buf.append(text)
            for line in text.splitlines():
                logger.debug("terraform_apply_output", line=line)

    stdout_buf: list[str] = []
    stderr_buf: list[str] = []
    try:
        await asyncio.wait_for(
            asyncio.gather(
                _collect_stream(proc.stdout, stdout_buf),
                _collect_stream(proc.stderr, stderr_buf),
            ),
            timeout=timeout or DEFAULT_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise TimeoutError("terraform apply exceeded timeout") from None

    await proc.wait()
    duration = time.monotonic() - started
    returncode = proc.returncode or 0
    stdout = "".join(stdout_buf)
    stderr = "".join(stderr_buf)
    _log_completed(command, returncode, duration, success=returncode == 0)

    resources_changed = _parse_apply_json(stdout)
    return ApplyResult(
        success=returncode == 0,
        stdout=stdout,
        stderr=stderr,
        duration_seconds=duration,
        resources_changed=resources_changed,
    )


async def apply_stream(
    working_dir: str,
    auto_approve: bool = False,
    *,
    timeout: float | None = None,
) -> AsyncGenerator[str, None]:
    """Stream apply output line-by-line, then run apply to completion separately if needed."""
    args = ["apply", "-input=false", "-no-color"]
    if auto_approve:
        args.append("-auto-approve")
    async for line in stream_terraform_output(args, working_dir, timeout=timeout):
        yield line


async def destroy(
    working_dir: str,
    target: str | None = None,
    *,
    timeout: float | None = None,
) -> DestroyResult:
    """Destroy infrastructure (non-interactive; uses -auto-approve)."""
    args = ["destroy", "-input=false", "-no-color", "-json", "-auto-approve"]
    if target:
        args.extend(["-target", target])

    code, stdout, stderr, duration = await _run_terraform(
        args, working_dir, timeout=timeout
    )
    destroyed: list[str] = []
    for line in stdout.splitlines():
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if obj.get("type") == "destroyed":
            addr = obj.get("hook", {}).get("resource", {}).get("addr")
            if addr:
                destroyed.append(addr)
        for rc in obj.get("resource_changes", []):
            if "delete" in rc.get("change", {}).get("actions", []):
                destroyed.append(rc.get("address", ""))

    destroyed = [d for d in destroyed if d]
    return DestroyResult(
        success=code == 0,
        stdout=stdout,
        stderr=stderr,
        duration_seconds=duration,
        destroyed=destroyed,
    )


async def show(working_dir: str, *, timeout: float | None = None) -> StateResult:
    code, stdout, stderr, duration = await _run_terraform(
        ["show", "-json", "-no-color"],
        working_dir,
        timeout=timeout,
    )
    resources = _parse_state_json(stdout) if code == 0 else []
    return StateResult(
        success=code == 0,
        stdout=stdout,
        stderr=stderr,
        duration_seconds=duration,
        resources=resources,
    )


async def validate(working_dir: str, *, timeout: float | None = None) -> ValidationResult:
    code, stdout, stderr, duration = await _run_terraform(
        ["validate", "-json", "-no-color"],
        working_dir,
        timeout=timeout,
    )
    valid, diagnostics = _parse_validate_json(stdout or stderr)
    return ValidationResult(
        success=code == 0 and valid,
        stdout=stdout,
        stderr=stderr,
        duration_seconds=duration,
        valid=valid,
        diagnostics=diagnostics,
    )


def _diff_before_after(
    before: dict[str, Any],
    after: dict[str, Any],
) -> list[tuple[str, Any, Any]]:
    """Return (attribute, expected, actual) for keys that differ."""
    diffs: list[tuple[str, Any, Any]] = []
    all_keys = set(before.keys()) | set(after.keys())
    for key in sorted(all_keys):
        b_val = before.get(key)
        a_val = after.get(key)
        if b_val != a_val:
            diffs.append((key, b_val, a_val))
    return diffs


def parse_refresh_only_drift(stdout: str) -> list[dict[str, Any]]:
    """Parse refresh-only plan JSON for per-attribute drift details."""
    drifted: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _process_rc(rc: dict[str, Any]) -> None:
        address = rc.get("address", "")
        if not address or address in seen:
            return
        change = rc.get("change", {})
        actions = set(change.get("actions", []))
        if not actions or actions == {"no-op"}:
            return
        before = change.get("before") or {}
        after = change.get("after") or {}
        if not isinstance(before, dict):
            before = {}
        if not isinstance(after, dict):
            after = {}
        attributes = [
            {"attribute": attr, "expected": expected, "actual": actual}
            for attr, expected, actual in _diff_before_after(before, after)
        ]
        if not attributes and "update" not in actions and "delete" not in actions:
            return
        seen.add(address)
        drifted.append(
            {
                "address": address,
                "resource_type": rc.get("type", ""),
                "name": rc.get("name", ""),
                "actions": list(actions),
                "attributes": attributes,
            }
        )

    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if "resource_changes" in obj:
            for rc in obj["resource_changes"]:
                _process_rc(rc)

    if not seen:
        try:
            plan_data = json.loads(stdout)
            for rc in plan_data.get("resource_changes", []):
                _process_rc(rc)
        except json.JSONDecodeError:
            pass

    return drifted


async def detect_drift_refresh_only(
    working_dir: str,
    *,
    timeout: float | None = None,
) -> DriftResult:
    """Run refresh-only plan; exit 2 indicates state vs reality drift."""
    args = [
        "plan",
        "-input=false",
        "-no-color",
        "-json",
        "-refresh-only",
        "-detailed-exitcode",
    ]
    command = [TERRAFORM_BIN, *args]
    _log_command(command, working_dir)
    started = time.monotonic()

    proc = await asyncio.create_subprocess_exec(
        *command,
        cwd=working_dir,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=os.environ.copy(),
    )

    try:
        stdout_b, stderr_b = await asyncio.wait_for(
            proc.communicate(),
            timeout=timeout or DEFAULT_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise TimeoutError(
            "terraform refresh-only drift detection exceeded timeout"
        ) from None

    duration = time.monotonic() - started
    stdout = stdout_b.decode(errors="replace")
    stderr = stderr_b.decode(errors="replace")
    returncode = proc.returncode or 0
    _log_completed(command, returncode, duration, success=returncode in (0, 2))

    parsed = parse_refresh_only_drift(stdout)
    if parsed:
        drifted = [
            DriftedResource(
                address=item["address"],
                resource_type=item["resource_type"],
                name=item["name"],
                actions=item.get("actions", ["update"]),
            )
            for item in parsed
        ]
    else:
        adds, changes, destroys, _ = _parse_plan_json(stdout)
        drifted = _plan_to_drift(adds + changes + destroys)
    has_drift = returncode == 2 or len(drifted) > 0

    return DriftResult(
        success=returncode in (0, 2),
        stdout=stdout,
        stderr=stderr,
        duration_seconds=duration,
        has_drift=has_drift,
        drifted_resources=drifted,
    )


async def detect_drift(working_dir: str, *, timeout: float | None = None) -> DriftResult:
    """Run plan with -detailed-exitcode; exit 2 indicates drift."""
    args = ["plan", "-input=false", "-no-color", "-json", "-detailed-exitcode"]
    command = [TERRAFORM_BIN, *args]
    _log_command(command, working_dir)
    started = time.monotonic()

    proc = await asyncio.create_subprocess_exec(
        *command,
        cwd=working_dir,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=os.environ.copy(),
    )

    try:
        stdout_b, stderr_b = await asyncio.wait_for(
            proc.communicate(),
            timeout=timeout or DEFAULT_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise TimeoutError("terraform drift detection exceeded timeout") from None

    duration = time.monotonic() - started
    stdout = stdout_b.decode(errors="replace")
    stderr = stderr_b.decode(errors="replace")
    returncode = proc.returncode or 0
    _log_completed(command, returncode, duration, success=returncode in (0, 2))

    adds, changes, destroys, _ = _parse_plan_json(stdout)
    all_changes = adds + changes + destroys
    drifted = _plan_to_drift(all_changes)
    has_drift = returncode == 2 or len(drifted) > 0

    return DriftResult(
        success=returncode in (0, 2),
        stdout=stdout,
        stderr=stderr,
        duration_seconds=duration,
        has_drift=has_drift,
        drifted_resources=drifted,
    )


# ---------------------------------------------------------------------------
# File / workspace helpers
# ---------------------------------------------------------------------------


async def write_hcl(working_dir: str, filename: str, content: str) -> Path:
    """Write generated HCL to disk under working_dir."""
    path = Path(working_dir) / filename
    logger.info("terraform_write_hcl", path=str(path), bytes=len(content))

    def _write() -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    return await asyncio.to_thread(_write)


async def clean_working_dir(working_dir: str) -> None:
    """Remove .terraform directory for a fresh init."""
    tf_dir = Path(working_dir) / ".terraform"

    def _clean() -> None:
        if tf_dir.exists():
            shutil.rmtree(tf_dir)
            logger.info("terraform_cleaned", path=str(tf_dir))

    await asyncio.to_thread(_clean)


class TerraformWorkspace:
    """Async context manager: temp dir, init on enter, cleanup on exit."""

    def __init__(self, *, prefix: str = "devops-agent-tf-", timeout: float | None = None) -> None:
        self._prefix = prefix
        self._timeout = timeout
        self._path: str | None = None

    @property
    def path(self) -> str:
        if self._path is None:
            raise RuntimeError("TerraformWorkspace is not entered")
        return self._path

    async def __aenter__(self) -> str:
        self._path = await asyncio.to_thread(
            tempfile.mkdtemp, prefix=self._prefix
        )
        logger.info("terraform_workspace_created", path=self._path)
        result = await init(self._path, timeout=self._timeout)
        if not result.success:
            await self._cleanup()
            raise RuntimeError(
                f"terraform init failed in workspace: {result.stderr}"
            )
        return self._path

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self._cleanup()

    async def _cleanup(self) -> None:
        if self._path and Path(self._path).exists():
            await asyncio.to_thread(shutil.rmtree, self._path, True)
            logger.info("terraform_workspace_removed", path=self._path)
        self._path = None
