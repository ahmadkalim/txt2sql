"""Local-only InsightProvider interface (disabled stub for future local model)."""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any


class InsightProvider(ABC):
    """Interface for post-query result analysis restricted strictly to local models."""

    allowed_scope: str = "local_only"

    @abstractmethod
    async def analyze_results(
        self,
        question: str,
        sql: str,
        rows: list[list[Any]],
    ) -> dict[str, Any]:
        """Analyze query result rows locally. Never wire to any cloud model."""


class DisabledLocalInsightProvider(InsightProvider):
    """Default disabled stub; returns no LLM-generated insight."""

    allowed_scope: str = "local_only"

    async def analyze_results(
        self,
        question: str,
        sql: str,
        rows: list[list[Any]],
    ) -> dict[str, Any]:
        return {
            "enabled": False,
            "allowed_scope": self.allowed_scope,
            "insight": None,
            "reason": "Local InsightProvider is a disabled stub.",
        }
