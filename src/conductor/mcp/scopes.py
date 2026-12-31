"""Execution-local overrides for workflow MCP configuration."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any


@dataclass(eq=False)
class MCPServerScope:
    """The effective child overrides and the resources owned by one child run."""

    overrides: dict[str, Any]
    cleanup: AsyncExitStack
    parent: MCPServerScope | None


class MCPServerScopes:
    """Share MCP overrides across a registry without sharing them across executions."""

    def __init__(self) -> None:
        self._current: ContextVar[MCPServerScope | None] = ContextVar(
            "mcp_server_scope", default=None
        )

    @property
    def current(self) -> MCPServerScope | None:
        """Return the scope inherited by this task, if any."""
        return self._current.get()

    def resolve(self, base: dict[str, Any] | None) -> dict[str, Any]:
        """Merge this execution's overrides with the provider or registry defaults."""
        current = self.current
        return {**(base or {}), **(current.overrides if current is not None else {})}

    @asynccontextmanager
    async def override(self, servers: dict[str, Any]) -> AsyncIterator[None]:
        """Install child overrides and release any resources opened in the scope."""
        async with AsyncExitStack() as cleanup:
            token = self._current.set(
                MCPServerScope(self.resolve(None) | servers, cleanup, self.current)
            )
            try:
                yield
            finally:
                self._current.reset(token)
