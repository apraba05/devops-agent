"""Tests for shared chat formatting."""

from orchestrator.chat import format_response_for_user


def test_format_message_field() -> None:
    text = format_response_for_user({"message": "All systems healthy."})
    assert text == "All systems healthy."


def test_format_awaiting_approval() -> None:
    text = format_response_for_user({"status": "awaiting_approval"})
    assert "approval" in text.lower()
