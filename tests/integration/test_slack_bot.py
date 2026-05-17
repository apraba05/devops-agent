"""Tests for Slack Web API tools (mocked httpx)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import tools.slack as slack


@pytest.fixture
def mock_post_response() -> dict:
    return {"ok": True, "ts": "1234567890.123456", "channel": "C123"}


@pytest.mark.asyncio
async def test_send_message(mock_post_response: dict) -> None:
    with patch.object(slack, "_api_post", new_callable=AsyncMock, return_value=mock_post_response):
        ts = await slack.send_message("C123", "hello")

    assert ts == "1234567890.123456"


@pytest.mark.asyncio
async def test_send_approval_request(mock_post_response: dict) -> None:
    with patch.object(slack, "_api_post", new_callable=AsyncMock, return_value=mock_post_response):
        blocks = [
            {
                "type": "actions",
                "elements": [
                    {"action_id": "approve_task", "value": "task-uuid"},
                    {"action_id": "reject_task", "value": "task-uuid"},
                ],
            }
        ]
        msg = await slack.send_approval_request(
            "C123",
            text="Approval required for task task-uuid",
            blocks=blocks,
            task_id="task-uuid",
        )

    assert msg.task_id == "task-uuid"
    assert msg.ts == "1234567890.123456"
    assert msg.status == "pending"
    assert "slack.com" in msg.url


@pytest.mark.asyncio
async def test_update_message(mock_post_response: dict) -> None:
    with patch.object(slack, "_api_post", new_callable=AsyncMock, return_value=mock_post_response):
        ok = await slack.update_message("C123", "1234567890.123456", "updated")

    assert ok is True


@pytest.mark.asyncio
async def test_create_channel() -> None:
    with patch.object(
        slack,
        "_api_post",
        new_callable=AsyncMock,
        return_value={"ok": True, "channel": {"id": "C999", "name": "opsagent-alerts"}},
    ):
        channel_id = await slack.create_channel("opsagent-alerts")

    assert channel_id == "C999"


@pytest.mark.asyncio
async def test_post_code_block(mock_post_response: dict) -> None:
    with patch.object(slack, "send_message", new_callable=AsyncMock, return_value="1.2"):
        ts = await slack.post_code_block("C123", "print('hi')", "python", "Snippet")

    assert ts == "1.2"


@pytest.mark.asyncio
async def test_api_error_raises() -> None:
    mock_response = MagicMock()
    mock_response.json.return_value = {"ok": False, "error": "channel_not_found"}
    mock_response.raise_for_status = MagicMock()

    mock_client = AsyncMock()
    mock_client.post = AsyncMock(return_value=mock_response)
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)

    with (
        patch.dict("os.environ", {"SLACK_BOT_TOKEN": "xoxb-test"}),
        patch("tools.slack.httpx.AsyncClient", return_value=mock_client),
        pytest.raises(slack.SlackAPIError, match="channel_not_found"),
    ):
        await slack.send_message("C404", "hello")
