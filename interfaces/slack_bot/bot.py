"""Slack Bolt application entry (re-exports from app.py)."""

from __future__ import annotations

from interfaces.slack_bot.app import create_slack_app, main, start_socket_mode

__all__ = ["create_slack_app", "main", "start_socket_mode"]
