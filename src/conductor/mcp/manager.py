"""MCP server manager for spawning and managing MCP server connections.

This module provides the MCPManager class that handles:
- Spawning MCP server processes using stdio transport
- Collecting tools from connected servers
- Executing tool calls and returning results
- Managing server lifecycle (connect, close)
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

logger = logging.getLogger(__name__)

# Try to import the MCP SDK
try:
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client
    from mcp.types import TextContent

    MCP_SDK_AVAILABLE = True
except ImportError:
    MCP_SDK_AVAILABLE = False
    ClientSession = None  # type: ignore[misc, assignment]
    StdioServerParameters = None  # type: ignore[misc, assignment]
    stdio_client = None  # type: ignore[misc, assignment]
    TextContent = None  # type: ignore[misc, assignment]


class MCPManager:
    """Manages MCP server connections and tool execution.

    This class handles the lifecycle of MCP server processes, including:
    - Connecting to servers via stdio transport
    - Collecting available tools from servers
    - Routing tool calls to the appropriate server
    - Cleaning up connections on close

    Tool names are prefixed with the server name to avoid collisions:
    `{server_name}__{tool_name}` (e.g., "web-search__search")

    Example:
        >>> manager = MCPManager()
        >>> await manager.connect_server(
        ...     name="web-search",
        ...     command="npx",
        ...     args=["-y", "open-websearch@latest"],
        ...     env={"MODE": "stdio"}
        ... )
        >>> tools = manager.get_all_tools()
        >>> result = await manager.call_tool("web-search__search", {"query": "python"})
        >>> await manager.close()
    """

    def __init__(self) -> None:
        """Initialize the MCP manager.

        Raises:
            ImportError: If MCP SDK is not installed.
        """
        if not MCP_SDK_AVAILABLE:
            raise ImportError("MCP SDK not installed. Install with: uv add 'mcp>=1.0.0'")

        self.sessions: dict[str, ClientSession] = {}
        self.tools: dict[str, list[dict[str, Any]]] = {}  # server -> tools
        self.tool_to_server: dict[str, str] = {}  # prefixed_name -> server
        self._owned_servers: list[tuple[asyncio.Event, asyncio.Task[None]]] = []

    async def connect_server(
        self,
        name: str,
        command: str,
        args: list[str] | None = None,
        env: dict[str, str] | None = None,
        timeout: int | None = None,
        tool_allowlist: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Connect to an MCP server and return its tools.

        Spawns the server process using stdio transport, initializes the
        session, and fetches the available tools.

        Args:
            name: Unique name for this server (used as tool prefix).
            command: Command to execute (e.g., "npx", "node").
            args: Command arguments.
            env: Environment variables for the server process.
            timeout: Connection timeout in seconds (not currently used).
            tool_allowlist: Allowed unprefixed tool names. None or "*" allows all.

        Returns:
            List of tool definitions from this server. Each tool dict contains:
            - name: Prefixed tool name ({server}__{tool})
            - description: Tool description
            - input_schema: JSON schema for tool input
            - server: Server name
            - original_name: Original tool name without prefix

        Raises:
            RuntimeError: If connection fails.
        """
        if not MCP_SDK_AVAILABLE:
            raise RuntimeError("MCP SDK not available")

        logger.info(f"Connecting to MCP server '{name}': {command} {args or []}")

        # Build server parameters
        server_params = StdioServerParameters(
            command=command,
            args=args or [],
            env=env,
        )

        stop = asyncio.Event()
        ready: asyncio.Future[tuple[ClientSession, list[dict[str, Any]]]] = (
            asyncio.get_running_loop().create_future()
        )
        task = asyncio.create_task(self._run_server(name, server_params, ready, stop))
        try:
            session, tools = await ready
        except BaseException:
            # Even a partially established connection must finish unwinding
            # before its caller can leave the workflow scope.
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise
        self._owned_servers.append((stop, task))
        if tool_allowlist is not None and "*" not in tool_allowlist:
            tools = [tool for tool in tools if tool["original_name"] in tool_allowlist]
        self._register_server(name, session, tools)
        return tools

    @staticmethod
    async def _run_server(
        name: str,
        server_params: StdioServerParameters,
        ready: asyncio.Future[tuple[ClientSession, list[dict[str, Any]]]],
        stop: asyncio.Event,
    ) -> None:
        # The MCP SDK uses AnyIO cancel scopes: enter and exit the transport
        # and session in the same task, even when an agent task starts a server
        # and the workflow task later closes it.
        try:
            async with (
                stdio_client(server_params) as (read_stream, write_stream),
                ClientSession(read_stream, write_stream) as session,
            ):
                await session.initialize()
                response = await session.list_tools()
                tools = [
                    {
                        "name": f"{name}__{tool.name}",
                        "description": tool.description or "",
                        "input_schema": tool.inputSchema,
                        "server": name,
                        "original_name": tool.name,
                    }
                    for tool in response.tools
                ]
                logger.info("Connected to MCP server %r with %d tools", name, len(tools))
                if ready.cancelled():
                    return
                ready.set_result((session, tools))
                await stop.wait()
        except asyncio.CancelledError:
            ready.cancel()
            raise
        except Exception as exc:
            if not ready.done():
                error = RuntimeError(f"Failed to connect to MCP server {name!r}: {exc}")
                error.__cause__ = exc
                ready.set_exception(error)
            else:
                logger.warning("Error closing MCP server %r: %s", name, exc)

    def _register_server(
        self, name: str, session: ClientSession, tools: list[dict[str, Any]]
    ) -> None:
        self.sessions[name] = session
        self.tools[name] = tools
        for tool in tools:
            self.tool_to_server[tool["name"]] = name

    def borrow_server(self, parent: MCPManager, name: str) -> bool:
        """Expose an already connected parent server without taking ownership."""
        session = parent.sessions.get(name)
        if session is None:
            return False
        self._register_server(name, session, parent.tools[name])
        return True

    async def call_tool(
        self,
        prefixed_name: str,
        arguments: dict[str, Any],
    ) -> str:
        """Call a tool by its prefixed name.

        Routes the tool call to the appropriate MCP server and returns
        the result as a string.

        Args:
            prefixed_name: Full tool name with server prefix (e.g., "web-search__search").
            arguments: Tool input arguments matching the tool's input schema.

        Returns:
            Tool result as a string. Text content is returned directly;
            other content types are stringified.

        Raises:
            ValueError: If the tool is not found.
            RuntimeError: If tool execution fails.
        """
        server_name = self.tool_to_server.get(prefixed_name)
        if not server_name:
            raise ValueError(f"Unknown tool: {prefixed_name}")

        session = self.sessions.get(server_name)
        if not session:
            raise RuntimeError(f"No session for server: {server_name}")

        # Extract original tool name (remove server prefix)
        original_name = prefixed_name.split("__", 1)[1]

        logger.debug(
            f"Calling MCP tool '{original_name}' on server '{server_name}' "
            f"with arguments: {arguments}"
        )

        try:
            result = await session.call_tool(original_name, arguments=arguments)

            # Extract text content from result
            # The result.content is a list of content items
            text_parts: list[str] = []
            for content in result.content:
                if isinstance(content, TextContent):
                    text_parts.append(content.text)
                elif hasattr(content, "text"):
                    # Fallback for other text-like content
                    text_parts.append(str(content.text))
                else:
                    # For non-text content, stringify it
                    text_parts.append(str(content))

            response_text = "\n".join(text_parts) if text_parts else ""

            # If no text content, try structured content
            if not response_text and result.structuredContent:
                response_text = str(result.structuredContent)

            logger.debug(f"MCP tool '{original_name}' returned: {response_text[:200]}...")
            return response_text

        except Exception as e:
            logger.error(f"MCP tool call failed: {prefixed_name}: {e}")
            raise RuntimeError(f"MCP tool call failed: {prefixed_name}: {e}") from e

    def get_all_tools(self) -> list[dict[str, Any]]:
        """Get all tools from all connected servers.

        Returns:
            List of all tool definitions across all servers.
        """
        all_tools: list[dict[str, Any]] = []
        for tools in self.tools.values():
            all_tools.extend(tools)
        return all_tools

    def get_server_tools(self, server_name: str) -> list[dict[str, Any]]:
        """Get tools from a specific server.

        Args:
            server_name: Name of the server.

        Returns:
            List of tool definitions from the specified server,
            or empty list if server not found.
        """
        return self.tools.get(server_name, [])

    def has_servers(self) -> bool:
        """Check if any servers are connected.

        Returns:
            True if at least one server is connected.
        """
        return len(self.sessions) > 0

    async def close(self) -> None:
        """Close owned connections and forget any borrowed ones."""
        owned, self._owned_servers = self._owned_servers, []
        self.sessions.clear()
        self.tools.clear()
        self.tool_to_server.clear()
        for stop, _ in owned:
            stop.set()
        if owned:
            await asyncio.gather(*(task for _, task in owned), return_exceptions=True)
