"""Shared tool implementations for agents."""

from __future__ import annotations

from typing import Any

from tools.base_tool import BaseTool

__all__ = [
    "BaseTool",
    "aws",
    "github",
    "pagerduty",
    "slack",
    "terraform",
]


def __getattr__(name: str) -> Any:
    import importlib

    submodules = {
        "aws": "tools.aws",
        "terraform": "tools.terraform",
        "github": "tools.github",
        "slack": "tools.slack",
        "pagerduty": "tools.pagerduty",
    }
    if name in submodules:
        return importlib.import_module(submodules[name])
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
