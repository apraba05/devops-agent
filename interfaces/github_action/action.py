"""GitHub Action entry point for CI/CD integration."""

from __future__ import annotations

import json
import os
import sys

import structlog

logger = structlog.get_logger(__name__)


def run_action() -> None:
    """Execute DevOps Agent as a GitHub Action step."""
    task_type = os.environ.get("TASK_TYPE", "")
    payload_raw = os.environ.get("TASK_PAYLOAD", "{}")
    payload = json.loads(payload_raw)

    logger.info("github_action_run", task_type=task_type)
    # TODO: invoke Orchestrator and write outputs for GITHUB_OUTPUT
    result = {"status": "stub", "task_type": task_type, "payload": payload}
    print(json.dumps(result))


if __name__ == "__main__":
    run_action()
    sys.exit(0)
