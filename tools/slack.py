"""Slack Web API async wrapper (httpx; separate from Bolt app)."""

from __future__ import annotations

import os
from typing import Any

import httpx
import structlog
from pydantic import BaseModel, Field

logger = structlog.get_logger(__name__)

SLACK_API_BASE = "https://slack.com/api"
DEFAULT_TIMEOUT_SECONDS = float(os.environ.get("SLACK_TIMEOUT_SECONDS", "30"))


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------


class SlackMessage(BaseModel):
    id: str = Field(description="Message timestamp (ts)")
    name: str = ""
    status: str = "sent"
    conclusion: str | None = None
    created_at: str = ""
    duration_seconds: float | None = None
    url: str = ""


class ApprovalMessage(BaseModel):
    ts: str
    channel: str
    task_id: str
    id: str = Field(description="Same as ts")
    name: str = "approval_request"
    status: str = "pending"
    conclusion: str | None = None
    created_at: str = ""
    duration_seconds: float | None = None
    url: str = ""


# ---------------------------------------------------------------------------
# HTTP client
# ---------------------------------------------------------------------------


class SlackAPIError(RuntimeError):
    def __init__(self, error: str, *, response: dict[str, Any] | None = None) -> None:
        super().__init__(error)
        self.error = error
        self.response = response or {}


def _bot_token() -> str:
    token = os.environ.get("SLACK_BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("SLACK_BOT_TOKEN environment variable is not set")
    return token


def _headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {_bot_token()}",
        "Content-Type": "application/json; charset=utf-8",
    }


async def _api_post(
    method: str,
    payload: dict[str, Any],
    *,
    timeout: float | None = None,
) -> dict[str, Any]:
    url = f"{SLACK_API_BASE}/{method}"
    logger.info("slack_api_call", method=method, channel=payload.get("channel"))

    async with httpx.AsyncClient(timeout=timeout or DEFAULT_TIMEOUT_SECONDS) as client:
        response = await client.post(url, headers=_headers(), json=payload)
        response.raise_for_status()
        data = response.json()

    if not data.get("ok"):
        error = data.get("error", "unknown_error")
        logger.error("slack_api_error", method=method, error=error)
        raise SlackAPIError(error, response=data)

    logger.info("slack_api_success", method=method)
    return data


def _permalink(channel: str, ts: str) -> str:
    compact_ts = ts.replace(".", "")
    return f"https://slack.com/archives/{channel}/p{compact_ts}"


def _message_result(channel: str, ts: str, *, name: str = "message") -> SlackMessage:
    return SlackMessage(
        id=ts,
        name=name,
        status="sent",
        created_at=ts,
        url=_permalink(channel, ts),
    )


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


async def send_message(
    channel: str,
    text: str,
    blocks: list[dict[str, Any]] | None = None,
) -> str:
    """Post a message; returns message ts."""
    payload: dict[str, Any] = {"channel": channel, "text": text}
    if blocks:
        payload["blocks"] = blocks

    data = await _api_post("chat.postMessage", payload)
    ts: str = data["ts"]
    logger.info("slack_message_sent", channel=channel, ts=ts)
    return ts


async def send_approval_request(
    channel: str,
    *,
    text: str,
    blocks: list[dict[str, Any]],
    task_id: str,
) -> ApprovalMessage:
    """Post a pre-built Block Kit approval message with Approve/Reject buttons."""
    data = await _api_post(
        "chat.postMessage",
        {
            "channel": channel,
            "text": text,
            "blocks": blocks,
        },
    )
    ts: str = data["ts"]
    return ApprovalMessage(
        ts=ts,
        channel=channel,
        task_id=task_id,
        id=ts,
        created_at=ts,
        url=_permalink(channel, ts),
    )


async def update_message(
    channel: str,
    ts: str,
    text: str,
    blocks: list[dict[str, Any]] | None = None,
) -> bool:
    payload: dict[str, Any] = {"channel": channel, "ts": ts, "text": text}
    if blocks:
        payload["blocks"] = blocks

    await _api_post("chat.update", payload)
    return True


async def create_channel(name: str) -> str:
    data = await _api_post(
        "conversations.create",
        {"name": name, "is_private": False},
    )
    channel: dict[str, Any] = data.get("channel", {})
    channel_id: str = channel.get("id", "")
    if not channel_id:
        raise SlackAPIError("missing_channel_id", response=data)
    logger.info("slack_channel_created", name=name, channel_id=channel_id)
    return channel_id


async def invite_users(channel: str, user_ids: list[str]) -> bool:
    """Invite users to a channel via conversations.invite when the API is available."""
    if not user_ids:
        return True
    try:
        await _api_post(
            "conversations.invite",
            {"channel": channel, "users": ",".join(user_ids)},
        )
        logger.info("slack_users_invited", channel=channel, count=len(user_ids))
        return True
    except SlackAPIError as exc:
        logger.warning("slack_invite_failed", channel=channel, error=str(exc))
        return False


async def post_code_block(
    channel: str,
    code: str,
    language: str,
    title: str,
) -> str:
    blocks: list[dict[str, Any]] = [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": title, "emoji": True},
        },
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": f"```{language}\n{code}\n```",
            },
        },
    ]
    return await send_message(channel, f"{title} ({language})", blocks=blocks)
