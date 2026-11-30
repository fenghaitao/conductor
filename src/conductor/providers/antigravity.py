"""Google Antigravity SDK provider — runs agents via the ``google-antigravity`` package.

Delegates the local agentic loop (file operations, shell execution, search, MCP
tool orchestration, and trajectory persistence) to Google's Antigravity runtime
harness (``localharness``) bundled with ``google-antigravity``, following the
same experimental-provider architecture as :mod:`conductor.providers.codex` and
:mod:`conductor.providers.claude_agent_sdk`.
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import json
import logging
import os
import shutil
from collections.abc import AsyncIterator, Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from pydantic import BaseModel

from conductor.engine.checkpoint import _conductor_run_dir
from conductor.exceptions import ProviderError, ValidationError
from conductor.executor.output import parse_json_output, validate_output
from conductor.providers._event_format import (
    emit_parse_recovery_event,
    extract_tool_result_text,
    format_tool_arguments,
)
from conductor.providers._output_shape import normalize_agent_output
from conductor.providers._recovery_prompt import build_parse_recovery_prompt
from conductor.providers._schema import SchemaDepthError, build_prompt_schema_properties
from conductor.providers.base import AgentOutput, AgentProvider, EventCallback
from conductor.providers.capabilities import ProviderCapabilities
from conductor.providers.reasoning import ReasoningEffort, resolve_reasoning_effort

if TYPE_CHECKING:
    from conductor.config.schema import AgentDef, OutputField


def _load_optional_symbol(module_names: tuple[str, ...], attr: str) -> Any:
    """Import ``attr`` from the first available module in ``module_names``."""
    for mod_name in module_names:
        with suppress(ImportError):
            mod = importlib.import_module(mod_name)
            value = getattr(mod, attr, None)
            if value is not None:
                return value
    return None


try:
    from google.antigravity import (  # ty: ignore[unresolved-import]
        Agent,
        CapabilitiesConfig,
        LocalAgentConfig,
    )
    from google.antigravity import types as agy_types  # ty: ignore[unresolved-import]

    ANTIGRAVITY_SDK_AVAILABLE = True
except ImportError:  # pragma: no cover - exercised via the availability flag
    ANTIGRAVITY_SDK_AVAILABLE = False
    Agent: Any = None
    CapabilitiesConfig: Any = None
    LocalAgentConfig: Any = None
    agy_types: Any = None

ModelTarget: Any = (
    _load_optional_symbol(
        ("google.antigravity.models", "google.antigravity.types"),
        "ModelTarget",
    )
    if ANTIGRAVITY_SDK_AVAILABLE
    else None
)
GeminiModelOptions: Any = (
    _load_optional_symbol(
        ("google.antigravity.models", "google.antigravity.types"),
        "GeminiModelOptions",
    )
    if ANTIGRAVITY_SDK_AVAILABLE
    else None
)
agy_policy: Any = (
    _load_optional_symbol(
        (
            "google.antigravity.hooks",
            "google.antigravity.policy",
            "google.antigravity.policies",
            "google.antigravity",
        ),
        "policy",
    )
    if ANTIGRAVITY_SDK_AVAILABLE
    else None
)

logger = logging.getLogger(__name__)

_DEFAULT_MODEL: Final[str] = "gemini-3.8-flash"
_MAX_SCHEMA_DEPTH: Final[int] = 10
_MAX_PARSE_RECOVERY_ATTEMPTS: Final[int] = 2
_HARNESS_ENV_VAR: Final[str] = "ANTIGRAVITY_HARNESS_PATH"
_SAVE_DIR_ENV_VAR: Final[str] = "CONDUCTOR_ANTIGRAVITY_SAVE_DIR"

# Conductor's unified effort levels mapped to GeminiModelOptions.thinking_level.
_EFFORT_MAP: Final[dict[str, str]] = {
    "low": "low",
    "medium": "medium",
    "high": "high",
    "xhigh": "extra_high",
}


@dataclass(slots=True)
class _TurnOutcome:
    """Collected result of streaming a single ``agent.chat()`` turn."""

    final_text: str
    structured_output: Any
    interrupted: bool
    turn_count: int
    usage: Any = None


@dataclass(slots=True)
class _UsageSnapshot:
    """Normalized token counts extracted from Antigravity usage metadata."""

    input_tokens: int | None = None
    output_tokens: int | None = None
    tokens_used: int | None = None
    cache_read_tokens: int | None = None


def _first_int_attr(obj: Any, names: tuple[str, ...]) -> int | None:
    """Return the first non-boolean integer attribute found on ``obj``."""
    if obj is None:
        return None
    for name in names:
        val = getattr(obj, name, None)
        if isinstance(val, int) and not isinstance(val, bool):
            return val
    return None


def _read_usage_object(usage: Any) -> _UsageSnapshot | None:
    """Extract normalized token counters from an SDK ``UsageMetadata`` object."""
    if usage is None:
        return None
    inp = _first_int_attr(usage, ("input_tokens", "prompt_tokens", "prompt_token_count"))
    out = _first_int_attr(
        usage, ("output_tokens", "completion_tokens", "candidates_token_count")
    )
    total = _first_int_attr(usage, ("total_tokens", "total_token_count"))
    cached = _first_int_attr(
        usage, ("cache_read_tokens", "cached_input_tokens", "cached_content_token_count")
    )
    if total is None and inp is not None and out is not None:
        total = inp + out
    if inp is None and out is None and total is None and cached is None:
        return None
    return _UsageSnapshot(
        input_tokens=inp,
        output_tokens=out,
        tokens_used=total,
        cache_read_tokens=cached,
    )


def _extract_conversation_id(sdk_agent: Any) -> str | None:
    """Read the active conversation ID from an initialized ``Agent`` instance."""
    direct = getattr(sdk_agent, "conversation_id", None)
    if direct:
        return str(direct)
    conversation = getattr(sdk_agent, "conversation", None)
    conv_id = getattr(conversation, "id", None) or getattr(
        conversation, "conversation_id", None
    )
    return str(conv_id) if conv_id else None


def _format_tool_name(chunk: Any) -> str:
    """Format a ``ToolCall`` or ``ToolResult`` tool identifier as a clean string."""
    raw_name = getattr(chunk, "name", None)
    if raw_name is None:
        name = "unknown"
    else:
        name = str(getattr(raw_name, "value", raw_name))
    server_name = getattr(chunk, "server_name", None)
    if server_name:
        return f"{server_name}/{name}"
    return name


def _is_chunk_kind(chunk: Any, kind_name: str) -> bool:
    """Match an Antigravity stream chunk by SDK class or class name."""
    sdk_cls = getattr(agy_types, kind_name, None) if agy_types is not None else None
    if isinstance(sdk_cls, type) and isinstance(chunk, sdk_cls):
        return True
    return type(chunk).__name__ == kind_name


class AntigravityProvider(AgentProvider):
    """Google Antigravity SDK provider.

    Executes agents locally using ``google.antigravity.Agent`` and
    ``LocalAgentConfig``, streaming semantic chunks (thoughts, text deltas,
    tool calls, and tool results) into Conductor's canonical event stream.
    """

    CAPABILITIES = ProviderCapabilities(
        tier="experimental",
        # Workflow-level ``runtime.mcp_servers`` (stdio and streamable HTTP)
        # are translated onto ``LocalAgentConfig.mcp_servers``.
        mcp_tools=True,
        # Per-agent ``tools: []`` disables all built-in and MCP tools.
        # Non-empty ``tools: [<names>]`` allowlists are refused because
        # workflow tool names do not map 1:1 to Antigravity BuiltinTools.
        workflow_tools_passthrough=False,
        # ``response.chunks`` yields Text, Thought, ToolCall, and ToolResult
        # items incrementally during turn execution.
        streaming_events=True,
        # ``Thought`` chunks are surfaced as ``agent_reasoning`` events.
        agent_reasoning_events=True,
        # Mapped onto ``GeminiModelOptions(thinking_level=...)``.
        reasoning_effort=("low", "medium", "high", "xhigh"),
        # Enforced via prompt schema injection plus in-session parse recovery
        # (with optional SDK structured_output fast-path when returned).
        structured_output="prompt_injection",
        # ``interrupt_signal`` cancels the active turn and returns partial output.
        interrupt=True,
        # Enforced across chat startup and chunk streaming via monotonic deadline.
        max_session_seconds=True,
        # Trajectories persist under ``save_dir`` and reattach via ``conversation_id``.
        checkpoint_resume=True,
        # Token usage is extracted from ``agent.conversation.total_usage`` / ``response.usage``.
        usage_tracking=True,
        # Each ``execute()`` manages an isolated ``Agent`` context.
        concurrent_safe=True,
        upstream_pin="google-antigravity>=0.1.24",
        maintainer="unassigned (experimental)",
    )

    def __init__(
        self,
        model: str | None = None,
        mcp_servers: dict[str, Any] | None = None,
        max_session_seconds: float | None = None,
        default_reasoning_effort: ReasoningEffort | None = None,
        skill_directories: list[str] | None = None,
        save_dir: str | Path | None = None,
        vertex: bool | None = None,
        api_key: str | None = None,
        project: str | None = None,
        location: str | None = None,
    ) -> None:
        """Initialize the Antigravity provider.

        Args:
            model: Default Gemini model identifier when an agent omits ``model:``.
            mcp_servers: Workflow-level MCP server configurations.
            max_session_seconds: Default wall-clock session timeout in seconds.
            default_reasoning_effort: Workflow-wide default reasoning effort.
            skill_directories: Resolved absolute skill directory paths forwarded
                as ``skills_paths`` on ``LocalAgentConfig``.
            save_dir: Directory where Antigravity persists conversation
                trajectories for ``conductor resume``. Defaults to
                ``$CONDUCTOR_ANTIGRAVITY_SAVE_DIR`` or
                ``<conductor_tmp>/antigravity-sessions``.
            vertex: Optional Vertex AI mode flag forwarded to ``LocalAgentConfig``.
            api_key: Optional API key forwarded to ``LocalAgentConfig``.
            project: Optional GCP project ID for Vertex AI mode.
            location: Optional GCP location/region for Vertex AI mode.

        Raises:
            ProviderError: If the ``google-antigravity`` package is not installed.
        """
        if not ANTIGRAVITY_SDK_AVAILABLE:
            raise ProviderError(
                "The 'google-antigravity' package is required for the antigravity "
                "provider but is not installed.",
                suggestion="Install it with: uv add 'google-antigravity>=0.1.24'",
            )

        self._default_model = model or _DEFAULT_MODEL
        self._mcp_servers: dict[str, Any] = dict(mcp_servers or {})
        self._max_session_seconds = max_session_seconds
        self._default_reasoning_effort = default_reasoning_effort
        self._skill_directories: list[str] = list(skill_directories or [])
        self._save_dir = Path(save_dir) if save_dir is not None else None
        self._vertex = vertex
        self._api_key = api_key
        self._project = project
        self._location = location

        self._session_ids: dict[str, str] = {}
        self._resume_session_ids: dict[str, str] = {}

    def get_session_ids(self) -> dict[str, str]:
        """Return checkpointable conversation IDs keyed by agent name."""
        return {**self._resume_session_ids, **self._session_ids}

    def set_resume_session_ids(self, ids: dict[str, str]) -> None:
        """Store checkpoint conversation IDs to resume on subsequent executions."""
        self._resume_session_ids = dict(ids or {})

    async def close(self) -> None:
        """Clean up provider resources (each execution manages its own Agent context)."""

    async def validate_connection(self) -> bool:
        """Verify that ``google-antigravity`` is importable and its harness binary exists.

        Follows the same offline readiness check as ``claude-agent-sdk``: avoids
        making a billable network call at startup while catching missing wheel
        binaries or broken ``ANTIGRAVITY_HARNESS_PATH`` overrides immediately.

        Returns:
            ``True`` when the SDK and runtime binary are locatable, ``False`` otherwise.
        """
        if not ANTIGRAVITY_SDK_AVAILABLE:
            return False

        explicit_harness = os.environ.get(_HARNESS_ENV_VAR)
        if explicit_harness is not None:
            candidate = Path(explicit_harness).expanduser()
            if candidate.is_file():
                return True
            logger.warning(
                "%s=%r does not point to an existing file.",
                _HARNESS_ENV_VAR,
                explicit_harness,
            )
            return False

        # Probe bundled wheel directories inside google.antigravity.
        try:
            import google.antigravity as agy_pkg  # ty: ignore[unresolved-import]

            pkg_file = getattr(agy_pkg, "__file__", None)
            if pkg_file:
                pkg_dir = Path(pkg_file).resolve().parent
                for pattern in ("*localharness*", "bin/*", "_bundled/*"):
                    for entry in pkg_dir.rglob(pattern):
                        if entry.is_file():
                            return True
        except Exception:
            logger.debug("Bundled Antigravity harness probe failed", exc_info=True)

        for binary_name in ("localharness", "agy"):
            if shutil.which(binary_name):
                return True

        logger.warning(
            "Antigravity runtime binary not found in the google-antigravity wheel, "
            "on PATH ('localharness' / 'agy'), or via %s. Install platform wheels "
            "with `pip install google-antigravity`.",
            _HARNESS_ENV_VAR,
        )
        return False

    def _resolve_save_dir(self) -> Path:
        """Resolve and create the directory used for trajectory persistence."""
        if self._save_dir is not None:
            base = self._save_dir
        else:
            env_dir = os.environ.get(_SAVE_DIR_ENV_VAR, "").strip()
            base = (
                Path(env_dir)
                if env_dir
                else _conductor_run_dir() / "antigravity-sessions"
            )
        resolved = base.expanduser().resolve()
        resolved.mkdir(parents=True, exist_ok=True)
        return resolved

    def _resolve_effort(self, agent: AgentDef) -> str | None:
        """Resolve and validate ``reasoning.effort`` for ``agent``."""
        effort = resolve_reasoning_effort(agent, self._default_reasoning_effort)
        if effort is None:
            return None
        mapped = _EFFORT_MAP.get(str(effort))
        if mapped is None:
            raise ValidationError(
                f"Agent '{agent.name}' requests reasoning effort {effort!r}, "
                "which the antigravity provider does not recognise.",
                suggestion="Use one of: low, medium, high, xhigh.",
            )
        return mapped

    def _build_model_spec(self, model_name: str, thinking_level: str | None) -> Any:
        """Build the ``model`` argument passed to ``LocalAgentConfig``.

        When no reasoning effort is requested, passes the plain model string
        so the SDK applies the model's native default. When an effort is set
        and ``ModelTarget`` / ``GeminiModelOptions`` are available, wraps both
        into ``ModelTarget(name=..., options=GeminiModelOptions(...))``.
        """
        if thinking_level is None:
            return model_name
        if ModelTarget is not None and GeminiModelOptions is not None:
            options = GeminiModelOptions(thinking_level=thinking_level)
            return ModelTarget(name=model_name, options=options)
        return model_name

    def _build_mcp_servers(self) -> list[Any]:
        """Translate Conductor MCP server configs (dict or ``MCPServerDef``) into SDK types."""
        if not self._mcp_servers:
            return []

        stdio_cls = getattr(agy_types, "McpStdioServer", None) if agy_types else None
        http_cls = (
            getattr(agy_types, "McpStreamableHttpServer", None) if agy_types else None
        )

        def _field(obj: Any, key: str, default: Any = None) -> Any:
            if isinstance(obj, Mapping):
                return obj.get(key, default)
            return getattr(obj, key, default)

        servers: list[Any] = []
        for name, srv in self._mcp_servers.items():
            srv_type = _field(srv, "type", "stdio") or "stdio"
            if srv_type == "stdio":
                if stdio_cls is None:
                    raise ProviderError(
                        "Installed google-antigravity SDK does not expose McpStdioServer."
                    )
                command = _field(srv, "command")
                args = _field(srv, "args") or []
                env = _field(srv, "env")
                kwargs: dict[str, Any] = {
                    "name": name,
                    "command": command,
                    "args": list(args),
                }
                if env:
                    kwargs["env"] = dict(env)
                servers.append(stdio_cls(**kwargs))
            elif srv_type == "http":
                if http_cls is None:
                    raise ProviderError(
                        "Installed google-antigravity SDK does not expose "
                        "McpStreamableHttpServer."
                    )
                url = _field(srv, "url")
                headers = _field(srv, "headers")
                kwargs = {"name": name, "url": url}
                if headers:
                    kwargs["headers"] = dict(headers)
                servers.append(http_cls(**kwargs))
            else:
                raise ProviderError(
                    f"MCP server '{name}' uses type={srv_type!r}, which the "
                    "antigravity provider does not support (legacy SSE was "
                    "replaced by Streamable HTTP in google-antigravity).",
                    suggestion="Use `type: stdio` or `type: http` (Streamable HTTP).",
                )
        return servers

    def _resolve_tool_config(
        self,
        tools: list[str] | None,
        agent: AgentDef,
    ) -> tuple[Any, list[Any] | None, list[Any]]:
        """Resolve ``(capabilities, policies, mcp_servers)`` for ``agent``.

        * ``agent.tools is None`` (and no workflow-level tool allowlist): grants
          full ``CapabilitiesConfig()``, permissive unattended ``allow_all``
          policy when available, and all configured ``runtime.mcp_servers``.
        * ``tools == []`` or ``agent.tools == []``: disables all built-in tools
          via ``CapabilitiesConfig(enabled_tools=[])`` and attaches no MCP servers.
        * Non-empty allowlist: raises ``ProviderError`` loudly rather than
          silently granting broader or mismatched native tools.
        """
        raw_agent_tools = agent.tools
        if raw_agent_tools is not None:
            if len(raw_agent_tools) > 0:
                raise ProviderError(
                    f"Agent '{agent.name}' declares tools={raw_agent_tools!r}, but "
                    "antigravity does not support per-agent workflow tool allowlists "
                    "(workflow tool names do not translate to Antigravity BuiltinTools).",
                    suggestion=(
                        "Remove the 'tools:' field to grant default Antigravity "
                        "capabilities, or set 'tools: []' to disable all tools."
                    ),
                )
            return CapabilitiesConfig(enabled_tools=[]), None, []

        if tools is not None:
            if len(tools) > 0:
                raise ProviderError(
                    f"Workflow declares a tool allowlist {tools!r} for agent "
                    f"'{agent.name}', which the antigravity provider cannot enforce.",
                    suggestion=(
                        "Remove workflow-level 'tools:' for antigravity workflows, "
                        "or set per-agent 'tools: []' to disable tools."
                    ),
                )
            return CapabilitiesConfig(enabled_tools=[]), None, []

        capabilities = CapabilitiesConfig()
        policies: list[Any] | None = None
        allow_all = getattr(agy_policy, "allow_all", None) if agy_policy is not None else None
        if callable(allow_all):
            policies = [allow_all()]
        mcp_servers = self._build_mcp_servers()
        return capabilities, policies, mcp_servers

    def _build_prompt_schema(self, output: dict[str, OutputField]) -> dict[str, Any]:
        """Build the prompt-facing JSON schema description for ``agent.output``."""
        try:
            return build_prompt_schema_properties(
                output, depth=0, max_depth=_MAX_SCHEMA_DEPTH
            )
        except SchemaDepthError as exc:
            raise ProviderError(
                f"Output schema nesting exceeds {_MAX_SCHEMA_DEPTH} levels"
            ) from exc

    def _build_local_config(
        self,
        agent: AgentDef,
        model_spec: Any,
        *,
        capabilities: Any,
        policies: list[Any] | None,
        mcp_servers: list[Any],
        save_dir: Path,
        resume_session_id: str | None,
    ) -> Any:
        """Assemble ``LocalAgentConfig`` for a single agent execution."""
        kwargs: dict[str, Any] = {
            "model": model_spec,
            "capabilities": capabilities,
            "save_dir": str(save_dir),
        }
        if agent.system_prompt:
            kwargs["system_instructions"] = agent.system_prompt
        if agent.working_dir:
            kwargs["workspaces"] = [agent.working_dir]
        if policies:
            kwargs["policies"] = policies
        if mcp_servers:
            kwargs["mcp_servers"] = mcp_servers
        if self._skill_directories:
            kwargs["skills_paths"] = list(self._skill_directories)
        if resume_session_id:
            kwargs["conversation_id"] = resume_session_id
        if self._vertex is not None:
            kwargs["vertex"] = self._vertex
        if self._api_key is not None:
            kwargs["api_key"] = self._api_key
        if self._project is not None:
            kwargs["project"] = self._project
        if self._location is not None:
            kwargs["location"] = self._location
        return LocalAgentConfig(**kwargs)

    @staticmethod
    def _safe_emit(
        event_callback: EventCallback | None,
        event_type: str,
        data: dict[str, Any],
    ) -> None:
        """Emit a Conductor event, swallowing subscriber errors."""
        if event_callback is None:
            return
        try:
            event_callback(event_type, data)
        except Exception:  # pragma: no cover - defensive
            logger.debug(
                "Antigravity event subscriber failed for %s", event_type, exc_info=True
            )

    @staticmethod
    async def _cancel_response(response: Any) -> None:
        """Best-effort cancellation of an in-flight ``ChatResponse``."""
        cancel = getattr(response, "cancel", None)
        if not callable(cancel):
            return
        try:
            maybe_coro = cancel()
            if inspect.isawaitable(maybe_coro):
                await maybe_coro
        except Exception:  # pragma: no cover - cancellation is best-effort
            logger.debug("Antigravity response.cancel() failed", exc_info=True)

    async def _await_with_guards(
        self,
        awaitable: Any,
        *,
        agent_name: str,
        max_session_seconds: float | None,
        deadline: float | None,
        turn_count: int,
        interrupt_signal: asyncio.Event | None,
    ) -> tuple[Any, bool]:
        """Await ``awaitable`` while racing ``interrupt_signal`` and ``deadline``.

        Returns ``(result, interrupted)``. Raises ``ProviderError`` if ``deadline``
        expires before completion.
        """
        loop = asyncio.get_running_loop()
        timeout: float | None = None
        if deadline is not None:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise ProviderError(
                    f"Agent '{agent_name}' exceeded maximum session duration of "
                    f"{max_session_seconds:.0f}s after {turn_count} turn(s)",
                    is_retryable=False,
                )
            timeout = remaining

        if interrupt_signal is None:
            try:
                if timeout is not None:
                    return await asyncio.wait_for(awaitable, timeout=timeout), False
                return await awaitable, False
            except TimeoutError as exc:
                raise ProviderError(
                    f"Agent '{agent_name}' exceeded maximum session duration of "
                    f"{max_session_seconds:.0f}s after {turn_count} turn(s)",
                    is_retryable=False,
                ) from exc

        if interrupt_signal.is_set():
            if inspect.iscoroutine(awaitable):
                awaitable.close()
            return None, True

        main_task = asyncio.ensure_future(awaitable)
        interrupt_task = asyncio.create_task(interrupt_signal.wait())
        try:
            done, _ = await asyncio.wait(
                {main_task, interrupt_task},
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not done:
                # Timed out before either completed.
                main_task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await main_task
                raise ProviderError(
                    f"Agent '{agent_name}' exceeded maximum session duration of "
                    f"{max_session_seconds:.0f}s after {turn_count} turn(s)",
                    is_retryable=False,
                )
            if interrupt_task in done and not main_task.done():
                main_task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await main_task
                return None, True
            return main_task.result(), False
        finally:
            if not interrupt_task.done():
                interrupt_task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await interrupt_task

    async def _try_extract_structured(self, response: Any) -> Any:
        """Read pre-parsed structured output from ``response`` if the SDK provides one."""
        attr = getattr(response, "structured_output", None)
        if attr is None:
            return None
        try:
            value = attr() if callable(attr) else attr
            if inspect.isawaitable(value):
                value = await value
            return value
        except Exception:
            logger.debug(
                "Antigravity response.structured_output() unavailable; falling back to text parse",
                exc_info=True,
            )
            return None

    async def _run_turn(
        self,
        sdk_agent: Any,
        prompt: str,
        *,
        agent_name: str,
        session_id: str | None,
        max_session_seconds: float | None,
        deadline: float | None,
        interrupt_signal: asyncio.Event | None,
        event_callback: EventCallback | None,
        starting_turn_count: int = 0,
    ) -> _TurnOutcome:
        """Send ``prompt`` via ``sdk_agent.chat()`` and stream all chunks."""
        self._safe_emit(
            event_callback,
            "agent_turn_start",
            {"turn": "awaiting_model", "session_id": session_id},
        )

        response, interrupted = await self._await_with_guards(
            sdk_agent.chat(prompt),
            agent_name=agent_name,
            max_session_seconds=max_session_seconds,
            deadline=deadline,
            turn_count=starting_turn_count,
            interrupt_signal=interrupt_signal,
        )
        if interrupted or response is None:
            return _TurnOutcome(
                final_text="",
                structured_output=None,
                interrupted=True,
                turn_count=starting_turn_count,
            )

        turn_count = starting_turn_count
        in_model_turn = False
        all_text_parts: list[str] = []
        step_text_parts: list[str] = []
        pending_tools: dict[str, str] = {}

        chunks_attr = getattr(response, "chunks", None)
        if chunks_attr is not None:
            chunk_iter: AsyncIterator[Any] = chunks_attr.__aiter__()
            use_rich_chunks = True
        elif hasattr(response, "__aiter__"):
            chunk_iter = response.__aiter__()
            use_rich_chunks = False
        else:
            chunk_iter = None  # type: ignore[assignment]
            use_rich_chunks = False

        if chunk_iter is not None:
            while True:
                try:
                    chunk, chunk_interrupted = await self._await_with_guards(
                        chunk_iter.__anext__(),
                        agent_name=agent_name,
                        max_session_seconds=max_session_seconds,
                        deadline=deadline,
                        turn_count=turn_count,
                        interrupt_signal=interrupt_signal,
                    )
                except StopAsyncIteration:
                    break
                except ProviderError:
                    await self._cancel_response(response)
                    raise

                if chunk_interrupted:
                    await self._cancel_response(response)
                    interrupted = True
                    break

                if not use_rich_chunks or isinstance(chunk, str):
                    text = str(chunk)
                    if text:
                        if not in_model_turn:
                            turn_count += 1
                            in_model_turn = True
                            self._safe_emit(
                                event_callback,
                                "agent_turn_start",
                                {"turn": turn_count, "session_id": session_id},
                            )
                        all_text_parts.append(text)
                        step_text_parts.append(text)
                        self._safe_emit(event_callback, "agent_message", {"content": text})
                elif _is_chunk_kind(chunk, "Thought"):
                    thought_text = getattr(chunk, "text", None) or ""
                    if thought_text:
                        if not in_model_turn:
                            turn_count += 1
                            in_model_turn = True
                            self._safe_emit(
                                event_callback,
                                "agent_turn_start",
                                {"turn": turn_count, "session_id": session_id},
                            )
                        self._safe_emit(
                            event_callback,
                            "agent_reasoning",
                            {"content": str(thought_text)},
                        )
                elif _is_chunk_kind(chunk, "Text"):
                    delta = getattr(chunk, "text", None) or ""
                    if delta:
                        if not in_model_turn:
                            turn_count += 1
                            in_model_turn = True
                            self._safe_emit(
                                event_callback,
                                "agent_turn_start",
                                {"turn": turn_count, "session_id": session_id},
                            )
                        text_str = str(delta)
                        all_text_parts.append(text_str)
                        step_text_parts.append(text_str)
                        self._safe_emit(
                            event_callback, "agent_message", {"content": text_str}
                        )
                elif _is_chunk_kind(chunk, "ToolCall"):
                    if not in_model_turn:
                        turn_count += 1
                        in_model_turn = True
                        self._safe_emit(
                            event_callback,
                            "agent_turn_start",
                            {"turn": turn_count, "session_id": session_id},
                        )
                    tool_name = _format_tool_name(chunk)
                    call_id = getattr(chunk, "id", None)
                    if call_id:
                        pending_tools[str(call_id)] = tool_name
                    self._safe_emit(
                        event_callback,
                        "agent_tool_start",
                        {
                            "tool_name": tool_name,
                            "arguments": format_tool_arguments(getattr(chunk, "args", None)),
                        },
                    )
                elif _is_chunk_kind(chunk, "ToolResult"):
                    call_id = getattr(chunk, "id", None)
                    raw_name = getattr(chunk, "name", None)
                    if raw_name:
                        tool_name = _format_tool_name(chunk)
                        if call_id:
                            pending_tools.pop(str(call_id), None)
                    elif call_id:
                        tool_name = pending_tools.pop(str(call_id), "unknown")
                    else:
                        tool_name = "unknown"

                    error_text = getattr(chunk, "error", None)
                    raw_result = (
                        error_text if error_text is not None else getattr(chunk, "result", None)
                    )
                    self._safe_emit(
                        event_callback,
                        "agent_tool_complete",
                        {
                            "tool_name": tool_name,
                            "result": extract_tool_result_text(raw_result),
                        },
                    )
                    # A completed tool call hands control back to the model for
                    # the next reasoning/answer iteration; reset step_text_parts
                    # so pre-tool chatter does not pollute final JSON output.
                    in_model_turn = False
                    step_text_parts = []
                    self._safe_emit(
                        event_callback,
                        "agent_turn_start",
                        {"turn": "awaiting_model", "session_id": session_id},
                    )

                # Mirror claude_agent_sdk / codex: check interrupt after processing
                # the arrived chunk so already-streamed content is preserved.
                if interrupt_signal is not None and interrupt_signal.is_set():
                    await self._cancel_response(response)
                    interrupted = True
                    break
        else:
            # Fallback for non-iterable response stubs exposing ``await response.text()``.
            text_fn = getattr(response, "text", None)
            if callable(text_fn):
                raw_text, text_interrupted = await self._await_with_guards(
                    text_fn(),
                    agent_name=agent_name,
                    max_session_seconds=max_session_seconds,
                    deadline=deadline,
                    turn_count=turn_count,
                    interrupt_signal=interrupt_signal,
                )
                if text_interrupted:
                    await self._cancel_response(response)
                    interrupted = True
                elif raw_text:
                    turn_count += 1
                    text_str = str(raw_text)
                    step_text_parts.append(text_str)
                    all_text_parts.append(text_str)
                    self._safe_emit(
                        event_callback,
                        "agent_turn_start",
                        {"turn": turn_count, "session_id": session_id},
                    )
                    self._safe_emit(
                        event_callback, "agent_message", {"content": text_str}
                    )

        structured = None if interrupted else await self._try_extract_structured(response)
        final_text = "".join(step_text_parts) if step_text_parts else "".join(all_text_parts)
        return _TurnOutcome(
            final_text=final_text,
            structured_output=structured,
            interrupted=interrupted,
            turn_count=turn_count,
            usage=getattr(response, "usage", None),
        )

    async def _resolve_content(
        self,
        outcome: _TurnOutcome,
        sdk_agent: Any,
        agent: AgentDef,
        *,
        prompt_schema: dict[str, Any] | None,
        session_id: str | None,
        max_session_seconds: float | None,
        deadline: float | None,
        event_callback: EventCallback | None,
    ) -> tuple[dict[str, Any], str]:
        """Parse and validate the final output, running in-session recovery on failure."""
        raw = outcome.final_text
        if not agent.output:
            return {"response": raw}, raw

        attempt = 0
        current_raw = raw
        current_structured = outcome.structured_output
        turn_count = outcome.turn_count
        last_error: Exception | None = None

        while attempt <= _MAX_PARSE_RECOVERY_ATTEMPTS:
            try:
                if current_structured is not None:
                    if isinstance(current_structured, BaseModel):
                        parsed: Any = current_structured.model_dump()
                    elif isinstance(current_structured, str):
                        parsed = parse_json_output(current_structured)
                    else:
                        parsed = current_structured
                else:
                    parsed = parse_json_output(current_raw)
                normalized = normalize_agent_output(parsed, agent.output)
                validate_output(normalized, agent.output)
                return normalized, current_raw
            except ValidationError as exc:
                last_error = exc
                is_schema_failure = not isinstance(
                    getattr(exc, "__cause__", None), json.JSONDecodeError
                )
            except Exception as exc:  # pragma: no cover - defensive
                last_error = exc
                is_schema_failure = False

            if outcome.interrupted:
                return {"response": current_raw}, current_raw

            attempt += 1
            if attempt > _MAX_PARSE_RECOVERY_ATTEMPTS:
                break

            emit_parse_recovery_event(
                event_callback,
                attempt=attempt,
                max_attempts=_MAX_PARSE_RECOVERY_ATTEMPTS,
                is_schema_failure=is_schema_failure,
                error=str(last_error),
            )
            recovery_prompt = build_parse_recovery_prompt(
                str(last_error),
                current_raw,
                prompt_schema or {},
                is_schema_failure=is_schema_failure,
            )
            retry_outcome = await self._run_turn(
                sdk_agent,
                recovery_prompt,
                agent_name=agent.name,
                session_id=session_id,
                max_session_seconds=max_session_seconds,
                deadline=deadline,
                interrupt_signal=None,
                event_callback=event_callback,
                starting_turn_count=turn_count,
            )
            if retry_outcome.interrupted:
                raise ProviderError(
                    f"Agent '{agent.name}' parse recovery was interrupted before completion."
                )
            current_raw = retry_outcome.final_text
            current_structured = retry_outcome.structured_output
            turn_count = retry_outcome.turn_count

        if isinstance(last_error, ValidationError):
            raise last_error
        raise ProviderError(
            f"Agent '{agent.name}' returned a response that could not be parsed "
            f"as JSON after {_MAX_PARSE_RECOVERY_ATTEMPTS} recovery attempts: "
            f"{last_error}",
            suggestion="Simplify the output schema, or check the model's instructions.",
        )

    @staticmethod
    def _extract_usage(
        sdk_agent: Any,
        baseline: _UsageSnapshot | None = None,
        turn_usage: Any = None,
    ) -> _UsageSnapshot:
        """Read token usage from ``sdk_agent.conversation.total_usage`` or ``response.usage``.

        When resuming an existing conversation, ``baseline`` holds the
        pre-turn cumulative counters so only tokens spent during *this*
        ``execute()`` call are reported on ``AgentOutput``.
        """
        conversation = getattr(sdk_agent, "conversation", None)
        total_usage = getattr(conversation, "total_usage", None)
        snap = _read_usage_object(total_usage)
        if snap is None:
            return _read_usage_object(turn_usage) or _UsageSnapshot()
        if baseline is None:
            return snap

        def _delta(curr: int | None, prev: int | None) -> int | None:
            if curr is None:
                return None
            if prev is None:
                return curr
            return max(0, curr - prev)

        inp = _delta(snap.input_tokens, baseline.input_tokens)
        out = _delta(snap.output_tokens, baseline.output_tokens)
        tot = _delta(snap.tokens_used, baseline.tokens_used)
        if tot is None and inp is not None and out is not None:
            tot = inp + out
        cached = _delta(snap.cache_read_tokens, baseline.cache_read_tokens)
        return _UsageSnapshot(
            input_tokens=inp,
            output_tokens=out,
            tokens_used=tot,
            cache_read_tokens=cached,
        )

    async def execute(
        self,
        agent: AgentDef,
        context: dict[str, Any],
        rendered_prompt: str,
        tools: list[str] | None = None,
        interrupt_signal: asyncio.Event | None = None,
        event_callback: EventCallback | None = None,
    ) -> AgentOutput:
        """Execute an agent via the Google Antigravity SDK.

        Args:
            agent: Agent definition from workflow configuration.
            context: Accumulated workflow context.
            rendered_prompt: Jinja2-rendered user prompt.
            tools: Resolved workflow tool allowlist (must be ``None`` or ``[]``).
            interrupt_signal: Optional event signalling mid-turn user interrupt.
            event_callback: Optional callback receiving canonical Conductor events.

        Returns:
            Normalized :class:`AgentOutput`.

        Raises:
            ProviderError: On SDK/runtime errors, timeouts, or unsupported tool lists.
            ValidationError: On invalid reasoning effort or schema mismatch after recovery.
        """
        # Validate configuration before spawning the localharness process (or
        # requiring Agent to be bound when tests exercise preflight checks).
        thinking_level = self._resolve_effort(agent)
        prompt_schema: dict[str, Any] | None = None
        full_prompt = rendered_prompt
        if agent.output:
            prompt_schema = self._build_prompt_schema(agent.output)
            schema_desc = json.dumps(prompt_schema, indent=2)
            full_prompt = (
                f"{rendered_prompt}\n\n"
                "**IMPORTANT: You MUST respond with a JSON object matching this schema:**\n"
                f"```json\n{schema_desc}\n```\n"
                "Return ONLY the JSON object, no other text."
            )

        if CapabilitiesConfig is None:
            raise ProviderError("Google Antigravity SDK is not available")
        capabilities, policies, mcp_servers = self._resolve_tool_config(tools, agent)

        if Agent is None or LocalAgentConfig is None:
            raise ProviderError("Google Antigravity SDK is not available")

        model_name = agent.model or self._default_model
        model_spec = self._build_model_spec(model_name, thinking_level)

        max_session_seconds = (
            agent.max_session_seconds
            if agent.max_session_seconds is not None
            else self._max_session_seconds
        )
        loop = asyncio.get_running_loop()
        deadline = (
            loop.time() + max_session_seconds
            if max_session_seconds is not None
            else None
        )

        save_dir = self._resolve_save_dir()
        resume_session_id = self._resume_session_ids.pop(agent.name, None)
        config = self._build_local_config(
            agent,
            model_spec,
            capabilities=capabilities,
            policies=policies,
            mcp_servers=mcp_servers,
            save_dir=save_dir,
            resume_session_id=resume_session_id,
        )

        session_id: str | None = resume_session_id
        try:
            async with Agent(config) as sdk_agent:
                discovered_id = _extract_conversation_id(sdk_agent)
                if discovered_id is not None:
                    session_id = discovered_id
                if session_id is not None:
                    self._session_ids[agent.name] = session_id

                # Snapshot prior usage when resuming so AgentOutput reports
                # this execution's delta rather than cumulative history.
                baseline_usage = (
                    _read_usage_object(
                        getattr(getattr(sdk_agent, "conversation", None), "total_usage", None)
                    )
                    if resume_session_id is not None
                    else None
                )

                outcome = await self._run_turn(
                    sdk_agent,
                    full_prompt,
                    agent_name=agent.name,
                    session_id=session_id,
                    max_session_seconds=max_session_seconds,
                    deadline=deadline,
                    interrupt_signal=interrupt_signal,
                    event_callback=event_callback,
                )

                # Re-check conversation_id in case the SDK mints it lazily on first chat().
                post_turn_id = _extract_conversation_id(sdk_agent)
                if post_turn_id is not None:
                    session_id = post_turn_id
                    self._session_ids[agent.name] = session_id

                content, final_raw = await self._resolve_content(
                    outcome,
                    sdk_agent,
                    agent,
                    prompt_schema=prompt_schema,
                    session_id=session_id,
                    max_session_seconds=max_session_seconds,
                    deadline=deadline,
                    event_callback=event_callback,
                )
                usage = self._extract_usage(
                    sdk_agent,
                    baseline=baseline_usage,
                    turn_usage=outcome.usage,
                )

        except (ProviderError, ValidationError):
            raise
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            raise ProviderError(
                f"Antigravity execution failed for agent '{agent.name}': {exc}",
                suggestion=(
                    "Check Gemini / Vertex AI credentials, model availability, "
                    "and that the Antigravity runtime binary is healthy."
                ),
                is_retryable=_is_retryable_exception(exc),
            ) from exc

        return AgentOutput(
            content=content,
            raw_response=final_raw,
            tokens_used=usage.tokens_used,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cache_read_tokens=usage.cache_read_tokens,
            model=model_name,
            partial=outcome.interrupted,
            session_id=session_id,
        )


def _is_retryable_exception(exc: Exception) -> bool:
    """Classify transient network / rate-limit / 5xx SDK errors as retryable."""
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    msg = str(exc).lower()
    retryable_markers = (
        "429",
        "rate limit",
        "resource_exhausted",
        "quota",
        "500",
        "502",
        "503",
        "504",
        "unavailable",
        "deadline exceeded",
        "connection reset",
        "temporarily unavailable",
    )
    return any(marker in msg for marker in retryable_markers)
