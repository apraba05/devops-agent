"""Base class for agent tools."""

from __future__ import annotations

from abc import ABC, abstractmethod

import structlog

logger = structlog.get_logger(__name__)


class BaseTool(ABC):
    """Abstract base for tools invoked by agents."""

    name: str = "base_tool"
    description: str = ""

    @abstractmethod
    async def execute(self, **kwargs: object) -> dict:
        """Run the tool with the given arguments."""
        ...

    def schema(self) -> dict:
        """Return the tool schema for LLM function calling."""
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": {"type": "object", "properties": {}},
        }
