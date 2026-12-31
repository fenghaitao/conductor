"""Claude MCP sessions survive child scopes that do not replace them."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import anyio
import pytest

from conductor.mcp import manager as mcp
from conductor.providers.claude import ClaudeProvider


@pytest.fixture
def fake_mcp_servers(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[list[str], list[str]]:
    opened: list[str] = []
    closed: list[str] = []

    @asynccontextmanager
    async def transport(params: Any) -> AsyncIterator[tuple[str, None]]:
        # Like the real SDK, require the same task to exit as entered.
        with anyio.CancelScope():
            opened.append(params.command)
            try:
                yield params.command, None
            finally:
                closed.append(params.command)

    @asynccontextmanager
    async def session(command: str, _stream: Any) -> AsyncIterator[Any]:
        count = 0

        async def initialize() -> None:
            pass

        async def list_tools() -> SimpleNamespace:
            return SimpleNamespace(
                tools=[
                    SimpleNamespace(name=name, description=None, inputSchema={})
                    for name in ("count", "other")
                ]
            )

        async def call_tool(_name: str, arguments: dict[str, Any]) -> SimpleNamespace:
            nonlocal count
            count += 1
            return SimpleNamespace(
                content=[mcp.TextContent(type="text", text=f"{command}:{count}")]
            )

        yield SimpleNamespace(initialize=initialize, list_tools=list_tools, call_tool=call_tool)

    monkeypatch.setattr(mcp, "stdio_client", transport)
    monkeypatch.setattr(mcp, "ClientSession", session)
    monkeypatch.setattr(ClaudeProvider, "_initialize_client", lambda self: None)
    return opened, closed


async def test_scoped_claude_mcp_reuses_unchanged_parent_sessions(
    fake_mcp_servers: tuple[list[str], list[str]],
) -> None:
    opened, closed = fake_mcp_servers
    provider = ClaudeProvider(
        mcp_servers={"stable": {"command": "stable"}, "swapped": {"command": "root"}}
    )

    async def connect() -> mcp.MCPManager:
        # The engine runs agents in other tasks which inherit the MCP scope.
        await asyncio.create_task(provider._ensure_mcp_connected())
        active = provider._active_mcp_manager()
        assert active is not None
        return active

    try:
        root = await connect()
        assert await root.call_tool("stable__count", {}) == "stable:1"
        assert await root.call_tool("swapped__count", {}) == "root:1"

        async with provider.mcp_scopes.override(
            {"swapped": {"command": "child"}, "extra": {"command": "extra"}}
        ):
            child = await connect()
            assert await child.call_tool("stable__count", {}) == "stable:2"
            assert await child.call_tool("swapped__count", {}) == "child:1"
            assert await child.call_tool("extra__count", {}) == "extra:1"

            async with provider.mcp_scopes.override({"nested": {"command": "nested"}}):
                nested = await connect()
                assert await nested.call_tool("extra__count", {}) == "extra:2"
                assert await nested.call_tool("nested__count", {}) == "nested:1"
            assert closed == ["nested"]
            assert await child.call_tool("extra__count", {}) == "extra:3"

        assert sorted(closed) == ["child", "extra", "nested"]
        assert provider._active_mcp_manager() is root
        assert await root.call_tool("stable__count", {}) == "stable:3"
        assert await root.call_tool("swapped__count", {}) == "root:2"
    finally:
        await provider.close()

    assert sorted(opened) == sorted(closed) == ["child", "extra", "nested", "root", "stable"]


@pytest.mark.parametrize(
    ("allowlist", "expected"),
    [(["count"], {"child__count"}), ([], set()), (["*"], {"child__count", "child__other"})],
)
async def test_scoped_claude_mcp_enforces_server_tool_allowlist(
    fake_mcp_servers: tuple[list[str], list[str]], allowlist: list[str], expected: set[str]
) -> None:
    provider = ClaudeProvider()
    async with provider.mcp_scopes.override({"child": {"command": "child", "tools": allowlist}}):
        await provider._ensure_mcp_connected()
        assert {tool["name"] for tool in provider._convert_mcp_tools_to_claude()} == expected
        manager = provider._active_mcp_manager()
        assert manager is not None
        for name in {"child__count", "child__other"}:
            if name in expected:
                assert (await manager.call_tool(name, {})).startswith("child:")
            else:
                with pytest.raises(ValueError, match="Unknown tool"):
                    await manager.call_tool(name, {})


async def test_distinct_claude_mcp_scopes_initialize_independently(
    fake_mcp_servers: tuple[list[str], list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    opened, closed = fake_mcp_servers
    provider = ClaudeProvider()
    blocked = asyncio.Event()
    release = asyncio.Event()
    transport = mcp.stdio_client

    @asynccontextmanager
    async def gated_transport(params: Any) -> AsyncIterator[tuple[Any, Any]]:
        async with transport(params) as streams:
            if params.command == "slow":
                blocked.set()
                await release.wait()
            yield streams

    monkeypatch.setattr(mcp, "stdio_client", gated_transport)

    async def connect_slow_scope() -> None:
        async with (
            provider.mcp_scopes.override({"tools": {"command": "slow"}}),
            asyncio.TaskGroup() as agents,
        ):
            agents.create_task(provider._ensure_mcp_connected())
            agents.create_task(provider._ensure_mcp_connected())

    async with asyncio.timeout(5), asyncio.TaskGroup() as scopes:
        scopes.create_task(connect_slow_scope())
        await blocked.wait()
        async with provider.mcp_scopes.override({"tools": {"command": "fast"}}):
            await provider._ensure_mcp_connected()
            manager = provider._active_mcp_manager()
            assert manager is not None
            assert await manager.call_tool("tools__count", {}) == "fast:1"
        assert closed == ["fast"]
        release.set()

    assert opened == ["slow", "fast"]
    assert closed == ["fast", "slow"]
    assert not provider._scoped_mcp_locks


async def test_first_claude_agent_in_nested_scope_keeps_inherited_servers_alive(
    fake_mcp_servers: tuple[list[str], list[str]],
) -> None:
    opened, closed = fake_mcp_servers
    provider = ClaudeProvider(
        mcp_servers={"root": {"command": "root"}, "swapped": {"command": "shadowed"}}
    )

    async def count(server: str) -> str:
        await provider._ensure_mcp_connected()
        manager = provider._active_mcp_manager()
        assert manager is not None
        return await manager.call_tool(f"{server}__count", {})

    try:
        async with provider.mcp_scopes.override({"middle": {"command": "middle"}}):
            async with provider.mcp_scopes.override(
                {"swapped": {"command": "nested"}, "leaf": {"command": "leaf"}}
            ):
                assert await count("root") == "root:1"
                assert await count("middle") == "middle:1"
                assert await count("swapped") == "nested:1"
                assert await count("leaf") == "leaf:1"
                assert set(opened) == {"root", "middle", "nested", "leaf"}
            assert set(closed) == {"nested", "leaf"}
            assert await count("middle") == "middle:2"
            assert await count("root") == "root:2"
            assert await count("swapped") == "shadowed:1"

        assert set(closed) == {"nested", "leaf", "middle"}
        async with provider.mcp_scopes.override({"sibling": {"command": "sibling"}}):
            assert await count("root") == "root:3"
            assert await count("swapped") == "shadowed:2"
        assert await count("root") == "root:4"
        assert await count("swapped") == "shadowed:3"
    finally:
        await provider.close()

    assert (
        sorted(opened)
        == sorted(closed)
        == ["leaf", "middle", "nested", "root", "shadowed", "sibling"]
    )
