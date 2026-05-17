"""Slack mrkdwn formatting helpers for DevOps Agent responses."""

from __future__ import annotations

import json
import re
from typing import Any

_STATUS_EMOJI: dict[str, str] = {
    "ok": "✅",
    "healthy": "✅",
    "success": "✅",
    "completed": "✅",
    "approved": "✅",
    "pending": "⏳",
    "running": "🔄",
    "warning": "⚠️",
    "degraded": "⚠️",
    "awaiting_approval": "🔐",
    "failed": "❌",
    "error": "❌",
    "rejected": "❌",
    "critical": "🔴",
    "unknown": "❔",
}


def status_emoji(status: str) -> str:
    """Map a status string to a Slack-friendly emoji."""
    key = (status or "unknown").strip().lower()
    return _STATUS_EMOJI.get(key, "❔")


def code_block(content: str, language: str = "") -> str:
    """Wrap content in a Slack fenced code block."""
    lang = language.strip()
    fence = f"```{lang}\n" if lang else "```\n"
    return f"{fence}{content.rstrip()}\n```"


def format_agent_response(result: dict[str, Any]) -> str:
    """Convert agent output (often markdown-ish) to Slack mrkdwn."""
    if not result:
        return "_No response from agent._"

    status = str(result.get("status", "unknown"))
    header = f"{status_emoji(status)} *Status:* `{status}`"

    parts: list[str] = [header]

    if summary := result.get("summary"):
        parts.append(str(summary))

    if message := result.get("message"):
        parts.append(str(message))

    for key in ("output", "details", "data"):
        if key in result and result[key] not in (None, "", {}):
            payload = result[key]
            if isinstance(payload, (dict, list)):
                text = json.dumps(payload, indent=2, default=str)
            else:
                text = str(payload)
            if len(text) > 3500:
                text = text[:3500] + "\n… _(truncated)_"
            parts.append(code_block(text, "json" if isinstance(payload, (dict, list)) else ""))

    body = "\n\n".join(parts)
    return _markdown_to_mrkdwn(body)


def format_error(exc: BaseException) -> str:
    """User-facing Slack error with type and retry hint."""
    exc_type = type(exc).__name__
    detail = str(exc).strip() or "An unexpected error occurred."
    retry = (
        "Try again in a moment, or rephrase your request. "
        "If this persists, check DevOps Agent logs and environment configuration."
    )
    return (
        f":warning: *Something went wrong* (`{exc_type}`)\n"
        f"{detail}\n\n"
        f"_{retry}_"
    )


def _markdown_to_mrkdwn(text: str) -> str:
    """Best-effort markdown → Slack mrkdwn conversion."""
    out = text
    out = re.sub(r"\*\*(.+?)\*\*", r"*\1*", out)
    out = re.sub(r"__(.+?)__", r"*\1*", out)
    out = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r"<\2|\1>", out)
    return out
