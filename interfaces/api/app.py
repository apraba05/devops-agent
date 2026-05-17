"""FastAPI application entry point (re-exports from main)."""

from __future__ import annotations

from interfaces.api.main import app, create_app, main

__all__ = ["app", "create_app", "main"]
