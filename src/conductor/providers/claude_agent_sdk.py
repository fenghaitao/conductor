"""Claude Agent SDK provider — delegates agentic loop to the claude-agent-sdk package."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from typing import TYPE_CHECKING, Any, Final, cast

from conductor.exceptions import ProviderError
from conductor.providers.base import AgentOutput, AgentProvider, EventCallback
from conductor.providers.capabilities import ProviderCapabilities
from conductor.providers.claude_agent_sdk_guard import ToolGuard

if TYPE_CHECKING:
    from conductor.config.schema import AgentDef, OutputField

try:
    from claude_agent_sdk import (  # ty: ignore[unresolved-import]
        ClaudeAgentOptions,
        HookMatcher,
        query,
    )

    CLAUDE_AGENT_SDK_AVAILABLE = True
except ImportError:
    CLAUDE_AGENT_SDK_AVAILABLE = False
    query: Any = None
    ClaudeAgentOptions: Any = None
    HookMatcher: Any = None

logger = logging.getLogger(__name__)


def _build_field_schema(field: OutputField, depth: int = 0) -> dict[str, Any]:
    """Translate a single ``OutputField`` into a JSON-Schema fragment.

    Recursively descends into object properties and array items. The depth
    cap (10) protects against pathological YAML that would otherwise blow
    the Python recursion limit during schema construction.

    Args:
        field: The output field definition from the workflow YAML.
        depth: Current recursion depth (internal — do not pass).

    Returns:
        A JSON-Schema fragment matching the field's type and constraints.

    Raises:
        ProviderError: If recursion exceeds 10 nested levels.
    """
    if depth > 10:
        raise ProviderError("Output schema nesting exceeds 10 levels")

    schema: dict[str, Any] = {"type": [field.type, "null"] if field.nullable else field.type}
    if field.description:
        schema["description"] = field.description
    if field.enum is not None:
        schema["enum"] = field.enum
    if field.pattern is not None:
        schema["pattern"] = field.pattern
    if field.minimum is not None:
        schema["minimum"] = field.minimum
    if field.maximum is not None:
        schema["maximum"] = field.maximum
    if field.min_length is not None:
        schema["minLength"] = field.min_length
    if field.max_length is not None:
        schema["maxLength"] = field.max_length
    if field.type == "object" and field.properties:
        schema["properties"] = _build_properties(field.properties, depth + 1)
        schema["required"] = [name for name, p in field.properties.items() if not p.optional]
    if field.type == "array" and field.items:
        schema["items"] = _build_field_schema(field.items, depth + 1)
    return schema


def _build_properties(fields: dict[str, OutputField], depth: int = 0) -> dict[str, Any]:
    """Translate a mapping of named ``OutputField`` definitions into JSON-Schema properties."""
    return {name: _build_field_schema(field, depth) for name, field in fields.items()}


def _build_output_format(output: dict[str, OutputField]) -> dict[str, Any]:
    """Build the ``output_format`` payload passed to ``ClaudeAgentOptions``.

    The SDK expects a wrapping ``{"type": "json_schema", "schema": ...}`` object
    around the actual JSON-Schema document. All declared fields are marked
    required in the schema sent to the SDK. Conductor does not currently
    validate the SDK's returned content against this schema — a missing
    key produces a dict with that key absent rather than a hard failure.
    If schema validation is added later, revisit this default.
    """
    return {
        "type": "json_schema",
        "schema": {
            "type": "object",
            "properties": _build_properties(output),
            "required": list(output.keys()),
        },
    }


# Default tool preset granted when an agent does not declare a `tools:` list.
# This mirrors the SDK's `claude_code` preset (filesystem, bash, web, etc.) —
# i.e. the same behavior the user gets when running the `claude` CLI directly.
_DEFAULT_TOOL_PRESET: dict[str, str] = {"type": "preset", "preset": "claude_code"}

# Display-only previews for the verbose CLI pretty-printer (NOT surfaced
# in events — see ``_TOOL_RESULT_PREVIEW_LEN`` below for the on-the-wire
# truncation).
_VERBOSE_ARG_PREVIEW_LEN: Final[int] = 200
_VERBOSE_RESULT_PREVIEW_LEN: Final[int] = 200
_REASONING_PREVIEW_LEN: Final[int] = 150

# ``_TOOL_RESULT_PREVIEW_LEN`` is load-bearing: it is the upper limit the
# dashboard and JSONL stream observe for ``agent_tool_complete`` results.
# Changing it changes what every downstream consumer sees.
_TOOL_RESULT_PREVIEW_LEN: Final[int] = 500

# Default SDK-recognized model when neither the agent nor the workflow sets
# one. The string must match a model alias accepted by the upstream
# ``claude-agent-sdk`` package; revalidate when bumping the upstream pin
# in pyproject.toml.
_DEFAULT_MODEL: Final[str] = "claude-sonnet-4-5"

# Defaults for the ``claude`` CLI that the SDK spawns. A variable already set
# in the environment wins, so users can still tune or turn off either one.
#
# - CLAUDE_CODE_PROMPT_CACHE_TTL: with API-key auth the CLI writes 5-minute
#   prompt-cache entries, so any pause longer than that (a long build or
#   simulation run through Bash) rewrites the whole context at the cache-write
#   price. One-hour entries survive those pauses and cost a cheap cache read.
# - CLAUDE_CODE_AUTO_COMPACT_WINDOW: on 1M-context models the CLI otherwise
#   compacts only near 1M tokens, so every turn re-reads a context that can
#   reach several hundred thousand tokens. 400K is the CLI's own compaction
#   window for 1M models; a model with a smaller window keeps its own limit.
_CLI_ENV_DEFAULTS: Final[dict[str, str]] = {
    "CLAUDE_CODE_PROMPT_CACHE_TTL": "1h",
    "CLAUDE_CODE_AUTO_COMPACT_WINDOW": "400000",
}


def _cli_env_defaults() -> dict[str, str]:
    """Return the CLI defaults the current environment does not already set.

    ``ClaudeAgentOptions.env`` overrides the inherited environment, so only
    unset keys are passed; an exported value, even an empty one, is kept.
    """
    return {key: value for key, value in _CLI_ENV_DEFAULTS.items() if key not in os.environ}


class ClaudeAgentSdkProvider(AgentProvider):
    """Claude Agent SDK provider.

    Uses the claude-agent-sdk package (async iterator API) to execute agents.
    The SDK manages the agentic loop, tool execution, and structured output
    extraction internally.
    """

    CAPABILITIES = ProviderCapabilities(
        tier="experimental",
        # MCP servers are rejected at the factory (no translation from
        # Conductor's MCP config to the SDK's MCP dict is implemented).
        mcp_tools=False,
        # Per-agent ``tools: []`` is honored (disables all tools). Per-agent
        # ``tools: [<names>]`` is refused loudly at execute time because
        # workflow tool names do not translate to Claude CLI tool IDs.
        # The capability records the strict end of that contract — when the
        # user declares a non-empty allowlist, the validator surfaces it as
        # an error before runtime hits the refusal.
        workflow_tools_passthrough=False,
        # The SDK yields messages incrementally via the async iterator —
        # ``agent_message`` / ``agent_tool_*`` events fire as they arrive.
        streaming_events=True,
        # ``ThinkingBlock`` content is forwarded as ``agent_reasoning``.
        agent_reasoning_events=True,
        # The SDK does expose an ``effort`` field on ClaudeAgentOptions,
        # but the provider does not currently wire ``agent.reasoning.effort``
        # through to it. Declare ``None`` until that plumbing exists.
        reasoning_effort=None,
        # The SDK's ``output_format={"type": "json_schema", ...}`` plus
        # follow-on JSON parsing approximates native schema enforcement,
        # but the model still occasionally returns prose. Mark as
        # prompt-injection to keep the validator honest.
        structured_output="prompt_injection",
        # ``interrupt_signal`` is checked between SDK messages and triggers
        # a partial-output return.
        interrupt=True,
        # ``max_session_seconds`` is enforced between messages via
        # ``time.monotonic()``.
        max_session_seconds=True,
        # The SDK's ``resume`` option reconnects ``query()`` to a prior
        # session's conversation history. Conductor captures the session id
        # opportunistically (see ``execute()``) and replays it via
        # ``set_resume_session_ids()`` on ``conductor resume``. Unlike the
        # Copilot provider, there is no graceful fallback if the stored id
        # is stale/expired — ``query()`` is a single call, not a separable
        # resume-then-create step, so a failed resume surfaces as a
        # ``ProviderError`` rather than silently starting fresh.
        checkpoint_resume=True,
        # Token counts come from ``ResultMessage.usage`` (cumulative
        # session total — see A4 fix).
        usage_tracking=True,
        # No global mutable state shared across calls — the SDK spawns
        # an independent subprocess per query() invocation.
        concurrent_safe=True,
        # Matches the ``claude-agent-sdk`` optional-dependency floor in
        # pyproject.toml (uv.lock currently resolves 0.2.87). Confirmed live
        # against 0.2.87 that ``ClaudeAgentOptions.resume`` (checkpoint_resume,
        # above) reconnects to a prior conversation's history, not just that
        # the SDK accepts the kwarg.
        upstream_pin="claude-agent-sdk>=0.1.64",
        maintainer="@lesandiz (best-effort)",
    )

    def __init__(
        self,
        model: str | None = None,
        max_turns: int | None = None,
        max_session_seconds: float | None = None,
        checkpoint_state: dict[str, Any] | None = None,
    ) -> None:
        if not CLAUDE_AGENT_SDK_AVAILABLE:
            raise ProviderError(
                "Claude Agent SDK not installed",
                suggestion="Install with: uv add 'claude-agent-sdk>=0.1.0'",
            )

        self._default_model = model or _DEFAULT_MODEL
        self._default_max_turns = max_turns if max_turns is not None else 50
        self._max_session_seconds = max_session_seconds
        self._session_ids: dict[str, str] = {}
        self._resume_session_ids: dict[str, str] = {}
        # Opt-in run-scoped tool guard (see ``claude_agent_sdk_guard``); a
        # resumed run keeps the settings it started with.
        self._guard = ToolGuard.from_env(checkpoint_state)

    def get_checkpoint_state(self) -> dict[str, dict[str, Any]]:
        """Persist the tool-guard settings (never credentials) for resume."""
        state = self._guard.state()
        return {"claude-agent-sdk": state} if state else {}

    def get_session_ids(self) -> dict[str, str]:
        """Get tracked session IDs for all executed agents.

        Returns a copy of the mapping from agent name to Claude Agent SDK
        session ID, captured opportunistically from the message stream
        during ``execute()`` (see the capture site in the ``async for``
        loop). The id is recorded as soon as it is known, so it is present
        even for a session that later fails (e.g. a ``max_session_seconds``
        timeout) — this is what lets ``conductor resume`` reconnect to it.

        Returns:
            Dict mapping agent names to their Claude Agent SDK session IDs.
        """
        return self._session_ids.copy()

    def set_resume_session_ids(self, ids: dict[str, str]) -> None:
        """Set session IDs to attempt resuming on next execution.

        When executing an agent, the provider checks this mapping for a
        stored session ID and passes it as ``ClaudeAgentOptions.resume``.
        Unlike the Copilot provider there is no fallback path: if the id is
        stale, ``query()`` raises and that surfaces as a ``ProviderError``.

        Args:
            ids: Mapping of agent names to session IDs from a checkpoint.
        """
        self._resume_session_ids = dict(ids)

    async def execute(
        self,
        agent: AgentDef,
        context: dict[str, Any],
        rendered_prompt: str,
        tools: list[str] | None = None,
        interrupt_signal: asyncio.Event | None = None,
        event_callback: EventCallback | None = None,
    ) -> AgentOutput:
        if query is None or ClaudeAgentOptions is None:
            raise ProviderError("Claude Agent SDK not available")

        # Verbose / full-mode flags drive optional diagnostic output. They
        # live in the CLI layer, so importing them couples this provider
        # to the CLI. Wrap defensively so library users (no CLI installed)
        # still get a working provider — just without the verbose pretty-printer.
        try:
            from conductor.cli.app import is_full, is_verbose

            verbose_enabled = is_verbose()
            full_enabled = is_full()
        except ImportError:
            verbose_enabled = False
            full_enabled = False

        model = agent.model or self._default_model
        max_turns = (
            agent.max_agent_iterations
            if agent.max_agent_iterations is not None
            else self._default_max_turns
        )

        # Per-agent ``max_session_seconds`` overrides the provider default,
        # matching Copilot / Claude semantics. ``None`` means "no timeout".
        max_session_seconds = (
            agent.max_session_seconds
            if agent.max_session_seconds is not None
            else self._max_session_seconds
        )

        sdk_tools, permission_mode = self._resolve_tool_config(tools, agent)

        # ``resume`` is mutually exclusive with ``session_id`` /
        # ``continue_conversation`` unless ``fork_session`` is also set —
        # neither is set here, so passing ``resume`` unconditionally
        # (None when absent) is safe. Revisit this comment if either of
        # those fields is ever added to the options below.
        resume_session_id = self._resume_session_ids.get(agent.name)

        # The opt-in tool guard: one callback for every tool (``matcher=None``).
        # The CLI runs PreToolUse hooks even with permission prompts bypassed,
        # and in the sub-agents it starts too.
        hooks = (
            {"PreToolUse": [HookMatcher(matcher=None, hooks=[self._guard.hook(agent.name)])]}
            if self._guard.active and sdk_tools != []
            else None
        )
        options = ClaudeAgentOptions(
            model=model,
            system_prompt=agent.system_prompt,
            output_format=_build_output_format(agent.output) if agent.output else None,
            max_turns=max_turns,
            permission_mode=permission_mode,
            tools=sdk_tools,
            cwd=agent.working_dir,
            resume=resume_session_id,
            env=_cli_env_defaults(),
            hooks=hooks,
        )

        content_parts: list[str] = []
        structured_output: Any = None
        total_input_tokens = 0
        total_output_tokens = 0
        result_model: str | None = model
        session_id: str | None = None
        turn_count = 0
        # Track pending tool_use IDs so we can pair them with ToolResultBlocks
        pending_tools: dict[str, str] = {}
        session_start = time.monotonic()

        try:
            # Signal "awaiting model" before entering the SDK iterator: the
            # SDK is about to make the first model call. Dashboards use this
            # to show a "waiting for model" spinner.
            if event_callback:
                _safe_callback(
                    event_callback,
                    "agent_turn_start",
                    {"turn": "awaiting_model"},
                )

            async for message in query(prompt=rendered_prompt, options=options):
                # Opportunistically capture the session id from whichever
                # message exposes it first. AssistantMessage, ResultMessage,
                # and Task*Message all promote it to a top-level
                # ``session_id`` attribute. The bare ``SystemMessage
                # (subtype="init", ...)`` has no such attribute; per the
                # CLI's documented init-payload convention it should carry
                # the id inside its raw ``data`` dict instead, so check
                # there too as a best effort (unverified against the SDK's
                # internal message parser — if the key isn't present this
                # is simply a no-op and the AssistantMessage capture below
                # still applies on the next message). Done before the
                # interrupt check so an interrupt landing on the very first
                # message still reports whatever id that message carried.
                if getattr(message, "session_id", None):
                    session_id = message.session_id
                else:
                    msg_data = getattr(message, "data", None)
                    if isinstance(msg_data, dict) and msg_data.get("session_id"):
                        session_id = msg_data["session_id"]

                # Record as soon as known (not only on successful return) so
                # a session that later fails (e.g. a max_session_seconds
                # timeout raised below) still has its id available to
                # ``get_session_ids()`` for the failure-path checkpoint.
                if session_id is not None:
                    self._session_ids[agent.name] = session_id

                if interrupt_signal is not None and interrupt_signal.is_set():
                    return self._build_output(
                        content_parts,
                        structured_output,
                        agent,
                        result_model,
                        total_input_tokens,
                        total_output_tokens,
                        partial=True,
                        session_id=session_id,
                    )

                # Wall-clock session timeout. The SDK does not expose a per-call
                # timeout, so enforce at each message boundary — the cheapest
                # cancellation point we have. The check is between messages
                # rather than around the full ``async for`` so we can return
                # a clean ProviderError rather than letting asyncio raise.
                if max_session_seconds is not None:
                    elapsed = time.monotonic() - session_start
                    if elapsed > max_session_seconds:
                        raise ProviderError(
                            f"Agent '{agent.name}' exceeded maximum session "
                            f"duration of {max_session_seconds:.0f}s "
                            f"after {turn_count} turn(s)",
                            is_retryable=False,
                        )

                msg_type = type(message).__name__

                if msg_type == "AssistantMessage":
                    msg = cast(Any, message)
                    # Iteration N begins when its assistant response arrives.
                    # Emit BEFORE processing blocks so per-parity rules the
                    # turn marker bounds the iteration's content events.
                    turn_count += 1
                    if event_callback:
                        # `session_id` may already be captured (from an
                        # earlier SystemMessage/init in this same `async for`)
                        # by the time the first turn's AssistantMessage
                        # arrives — attach it opportunistically so a step
                        # interrupted mid-turn still has a session id on
                        # disk, not just on the final AgentOutput. `None`
                        # when not yet known (e.g. the SDK didn't expose it
                        # on the init message) — same best-effort contract
                        # as the final `session_id` capture above.
                        _safe_callback(
                            event_callback,
                            "agent_turn_start",
                            {"turn": turn_count, "session_id": session_id},
                        )

                    blocks = getattr(msg, "content", None)
                    has_tool_use = False
                    if blocks:
                        has_tool_use = any(
                            (getattr(b, "type", None) or type(b).__name__)
                            in ("tool_use", "ToolUseBlock")
                            for b in blocks
                        )
                        self._process_assistant_blocks(
                            blocks,
                            content_parts,
                            pending_tools,
                            event_callback,
                            verbose_enabled,
                            full_enabled,
                        )

                    if hasattr(msg, "model") and msg.model:
                        result_model = msg.model
                    if hasattr(msg, "usage") and msg.usage:
                        total_input_tokens += msg.usage.get("input_tokens", 0)
                        total_output_tokens += msg.usage.get("output_tokens", 0)

                    # If this turn requested tool calls, the SDK will run
                    # them and then make another model call. Signal
                    # "awaiting model" again so the spinner stays on
                    # through the tool roundtrip.
                    if has_tool_use and event_callback:
                        _safe_callback(
                            event_callback,
                            "agent_turn_start",
                            {"turn": "awaiting_model"},
                        )

                elif msg_type == "UserMessage":
                    msg_content = getattr(message, "content", None)
                    if msg_content:
                        self._process_tool_results(
                            msg_content,
                            pending_tools,
                            event_callback,
                            verbose_enabled,
                            full_enabled,
                        )

                elif msg_type == "ResultMessage":
                    msg = cast(Any, message)
                    if getattr(msg, "structured_output", None) is not None:
                        structured_output = msg.structured_output
                    elif getattr(msg, "result", None) and not content_parts:
                        content_parts.append(msg.result)
                    # ``ResultMessage.usage`` is the CUMULATIVE session total
                    # (per the SDK docstring on ApiUsage.apiUsage). Replace
                    # rather than add — the per-AssistantMessage running sum
                    # exists only as a fallback when no ResultMessage arrives
                    # (e.g. mid-stream interrupt).
                    if hasattr(msg, "usage") and msg.usage:
                        total_input_tokens = msg.usage.get("input_tokens", total_input_tokens)
                        total_output_tokens = msg.usage.get("output_tokens", total_output_tokens)
                    if getattr(msg, "is_error", False):
                        raise ProviderError(
                            self._build_error_message(msg),
                            is_retryable=_is_retryable_result(msg),
                        )

        except ProviderError:
            self._warn_if_session_id_missing(agent, session_id)
            raise
        except asyncio.CancelledError:
            # Do NOT translate into ProviderError — upstream interrupt
            # handlers rely on CancelledError to unwind cleanly. No
            # session-id warning here either: cancellation isn't a
            # checkpoint-on-failure path.
            raise
        except Exception as e:
            self._warn_if_session_id_missing(agent, session_id)
            raise ProviderError(
                f"Claude Agent SDK execution error: {e}",
                suggestion=_classify_error_suggestion(e),
                is_retryable=_is_retryable_exception(e),
            ) from e

        self._warn_if_session_id_missing(agent, session_id)

        return self._build_output(
            content_parts,
            structured_output,
            agent,
            result_model,
            total_input_tokens,
            total_output_tokens,
            session_id=session_id,
        )

    @staticmethod
    def _warn_if_session_id_missing(agent: AgentDef, session_id: str | None) -> None:
        """Log once, on the way out of ``execute()``, if no session id ever
        surfaced this run — a checkpoint saved after this call has nothing
        to resume for this agent (see the capture site inside the ``async
        for`` loop, and ``get_session_ids()``). Not called on the interrupt
        or ``CancelledError`` exits, since those aren't checkpoint-on-failure
        paths and calling it there would assert something false about what
        happens next.
        """
        if session_id is None:
            logger.warning(
                "Claude Agent SDK never surfaced a session id for agent "
                "'%s' this run; it will not be resumable via conductor resume.",
                agent.name,
            )

    async def validate_connection(self) -> bool:
        """Check that the SDK is importable and the ``claude`` CLI is locatable.

        Mirrors the SDK's own CLI lookup logic (bundled binary first, then
        ``shutil.which``, then the SDK's hardcoded fallback locations). We
        avoid an actual API round-trip because that would require valid
        credentials and consume tokens — caller code can still surface auth
        failures at first ``execute()``.

        Returns:
            True when both the SDK import and CLI lookup succeed.
        """
        if not CLAUDE_AGENT_SDK_AVAILABLE:
            return False

        import shutil
        from pathlib import Path

        # Bundled CLI takes precedence (matches the SDK's own resolution).
        try:
            import claude_agent_sdk  # ty: ignore[unresolved-import]

            sdk_dir = Path(claude_agent_sdk.__file__).parent
            for candidate in (sdk_dir / "_bundled" / "claude",):
                if candidate.exists() and candidate.is_file():
                    return True
        except Exception:
            logger.debug("Bundled CLI probe failed", exc_info=True)

        if shutil.which("claude"):
            return True

        # SDK's hardcoded fallback locations — keep in sync with
        # claude_agent_sdk._internal.transport.subprocess_cli._find_cli.
        for path in (
            Path.home() / ".npm-global/bin/claude",
            Path("/usr/local/bin/claude"),
            Path.home() / ".local/bin/claude",
            Path.home() / "node_modules/.bin/claude",
            Path.home() / ".yarn/bin/claude",
            Path.home() / ".claude/local/claude",
        ):
            if path.exists() and path.is_file():
                return True

        logger.warning(
            "Claude CLI not found on PATH, in bundled package, or in any "
            "known fallback location. Install with `npm install -g "
            "@anthropic-ai/claude-code`."
        )
        return False

    async def close(self) -> None:
        pass

    @staticmethod
    def _resolve_tool_config(
        tools: list[str] | None,
        agent: AgentDef,
    ) -> tuple[Any, str | None]:
        """Resolve the SDK ``tools`` and ``permission_mode`` for an agent.

        Conductor's ``tools:`` allowlist contains workflow-tool names that
        resolve through ``runtime.tools`` — they are NOT Claude CLI tool
        identifiers. We therefore refuse to forward a non-empty allowlist
        to the SDK rather than silently grant the wrong native tools.

        Semantics:

        * ``tools is None`` — no allowlist declared. Fall back to the
          ``claude_code`` preset (filesystem, bash, web) and bypass
          permissions, matching what the user gets from the bare
          ``claude`` CLI. Backward compatible.
        * ``tools == []`` — explicit "no tools" request. Pass an empty
          list to the SDK so all tools are disabled. Drop the permission
          bypass because there are no tools to permit.
        * ``tools`` non-empty — raise ``ProviderError``. Workflow tool
          name → CLI tool ID translation is not implemented (tracked as
          a follow-up). Silently dropping the allowlist would be a
          security regression; silently passing it through could grant
          the wrong native tool. Refuse loudly.

        Args:
            tools: The workflow ``tools:`` allowlist for this agent.
            agent: The agent definition (used for the error message).

        Returns:
            A ``(sdk_tools, permission_mode)`` tuple suitable for
            ``ClaudeAgentOptions``.

        Raises:
            ProviderError: If ``tools`` is a non-empty list.
        """
        if tools is None:
            return _DEFAULT_TOOL_PRESET, "bypassPermissions"
        if not tools:
            return [], None
        raise ProviderError(
            f"Agent '{agent.name}' declares tools={tools!r}, but "
            "claude-agent-sdk does not support per-agent workflow tool "
            "allowlists (workflow tool names do not translate to Claude "
            "CLI tool IDs).",
            suggestion=(
                "Remove the 'tools:' field to grant the full claude_code "
                "preset, or set 'tools: []' to disable all tools."
            ),
        )

    @staticmethod
    def _process_assistant_blocks(
        blocks: list[Any],
        content_parts: list[str],
        pending_tools: dict[str, str],
        event_callback: EventCallback | None,
        verbose: bool = False,
        full_mode: bool = False,
    ) -> None:
        """Dispatch the content blocks of an ``AssistantMessage``.

        Appends text blocks to ``content_parts`` (the final-output buffer),
        forwards thinking blocks via ``agent_reasoning``, and registers
        tool_use blocks in ``pending_tools`` for later pairing with their
        results in :meth:`_process_tool_results`.

        Args:
            blocks: The ``AssistantMessage.content`` list.
            content_parts: Mutable list of text fragments accumulated so far.
            pending_tools: Mutable mapping of tool_use_id → tool_name.
            event_callback: Optional event forwarder.
            verbose: When True, also write to the verbose console.
            full_mode: When True, include argument / result previews.
        """
        for block in blocks:
            # Some SDK versions report block kind via a ``type`` string field
            # (snake_case), others rely on the dataclass class name (CamelCase).
            # Match both so we are robust to either packaging.
            block_type = getattr(block, "type", None) or type(block).__name__

            if block_type in ("text", "TextBlock"):
                text = getattr(block, "text", "")
                if text:
                    content_parts.append(text)
                    if event_callback:
                        _safe_callback(event_callback, "agent_message", {"content": text})

            elif block_type in ("thinking", "ThinkingBlock"):
                thinking = getattr(block, "thinking", "")
                if thinking:
                    if event_callback:
                        _safe_callback(
                            event_callback,
                            "agent_reasoning",
                            {"content": thinking},
                        )
                    if verbose:
                        _log_event_verbose("agent_reasoning", {"content": thinking}, full_mode)

            elif block_type in ("tool_use", "ToolUseBlock"):
                tool_name = getattr(block, "name", "unknown")
                tool_id = getattr(block, "id", "")
                tool_input = getattr(block, "input", {})
                pending_tools[tool_id] = tool_name
                data = {"tool_name": tool_name, "arguments": tool_input}
                if event_callback:
                    _safe_callback(event_callback, "agent_tool_start", data)
                if verbose:
                    _log_event_verbose("agent_tool_start", data, full_mode)

    @staticmethod
    def _process_tool_results(
        blocks: list[Any],
        pending_tools: dict[str, str],
        event_callback: EventCallback | None,
        verbose: bool = False,
        full_mode: bool = False,
    ) -> None:
        """Pair ``ToolResultBlock`` entries with their pending tool_use IDs.

        Emits ``agent_tool_complete`` for every result, looking up the
        original tool_name from ``pending_tools`` by ``tool_use_id``. If
        the SDK ever delivers a result without a matching pending entry
        (recovered session, races, etc.), the tool_name falls back to
        ``"unknown"`` rather than dropping the event.

        Args:
            blocks: The ``UserMessage.content`` list (a mix of tool results
                and prose).
            pending_tools: Mapping of tool_use_id → tool_name; entries are
                consumed (popped) as their results arrive.
            event_callback: Optional event forwarder.
            verbose: When True, also write to the verbose console.
            full_mode: When True, include result preview.
        """
        for block in blocks:
            block_type = getattr(block, "type", None) or type(block).__name__
            if block_type not in ("tool_result", "ToolResultBlock"):
                continue

            tool_use_id = getattr(block, "tool_use_id", "")
            tool_name = pending_tools.pop(tool_use_id, "unknown")
            content = getattr(block, "content", "")
            result_str = str(content)[:_TOOL_RESULT_PREVIEW_LEN] if content else None
            data = {"tool_name": tool_name, "result": result_str}

            if event_callback:
                _safe_callback(event_callback, "agent_tool_complete", data)
            if verbose:
                _log_event_verbose("agent_tool_complete", data, full_mode)

    @staticmethod
    def _build_error_message(message: Any) -> str:
        parts: list[str] = []

        errors = getattr(message, "errors", None)
        if errors:
            parts.append("; ".join(str(e) for e in errors))

        result = getattr(message, "result", None)
        if result:
            parts.append(str(result))

        stop_reason = getattr(message, "stop_reason", None)
        if stop_reason:
            parts.append(f"stop_reason={stop_reason}")

        num_turns = getattr(message, "num_turns", None)
        if num_turns is not None:
            parts.append(f"after {num_turns} turns")

        if parts:
            return f"Claude Agent SDK execution failed: {', '.join(parts)}"
        return "Claude Agent SDK execution failed (no details available)"

    @staticmethod
    def _build_output(
        content_parts: list[str],
        structured_output: Any,
        agent: AgentDef,
        model: str | None,
        input_tokens: int,
        output_tokens: int,
        partial: bool = False,
        session_id: str | None = None,
    ) -> AgentOutput:
        """Assemble the final ``AgentOutput`` from accumulated execution state.

        Resolution order for ``content``:

        1. SDK-provided ``structured_output`` (preferred — already parsed by
           the SDK from a JSON-Schema response).
        2. JSON-parsed concatenation of text blocks (when ``agent.output`` is
           declared — fails loudly with ``ValidationError`` on parse error
           unless this is partial output, in which case the raw text is
           wrapped under ``{"response": ...}``).
        3. Bare ``{"response": ...}`` wrapper (when no schema declared).

        Args:
            content_parts: Text fragments captured from AssistantMessages.
            structured_output: SDK ``ResultMessage.structured_output`` value.
            agent: Agent definition (used for schema awareness and error msg).
            model: SDK-reported model identifier.
            input_tokens: Cumulative input tokens.
            output_tokens: Cumulative output tokens.
            partial: True when the output is from a mid-stream interrupt.
                Disables strict schema enforcement so partial best-effort
                output is preferred over hard failure.
            session_id: The SDK-reported session id for this execution, or
                ``None`` if no message carrying one arrived yet.

        Returns:
            Populated ``AgentOutput`` ready to return from :meth:`execute`.

        Raises:
            ValidationError: If ``agent.output`` is declared, this is not
                a partial output, and the response cannot be parsed as JSON.
        """
        from conductor.exceptions import ValidationError

        if structured_output is not None:
            if isinstance(structured_output, dict):
                content = structured_output
            elif isinstance(structured_output, str):
                try:
                    content = json.loads(structured_output)
                except json.JSONDecodeError as e:
                    # If the agent declared a schema, a non-JSON
                    # structured_output value is a contract violation —
                    # downstream routes/templates assume the schema holds.
                    # Tolerate only on partial output (interrupt) where
                    # we'd rather surface what we have than nothing.
                    if agent.output and not partial:
                        raise ValidationError(
                            f"Agent '{agent.name}' declared an output schema "
                            f"but returned non-JSON structured_output: "
                            f"{structured_output[:200]!r}",
                            suggestion=(
                                "Ensure the prompt instructs the model to "
                                "emit JSON matching the declared `output:` "
                                "fields, or remove the `output:` schema."
                            ),
                        ) from e
                    content = {"response": structured_output}
            else:
                # The SDK returned ``structured_output`` of a shape the
                # provider does not understand (not a dict, not a str —
                # likely an SDK version drift). If the agent declared an
                # output schema, silently coercing to ``{"response": ...}``
                # would violate the schema contract; downstream routes /
                # templates that key off declared fields would then fail
                # with confusing KeyError / UndefinedError in unrelated
                # parts of the workflow.
                if agent.output and not partial:
                    raise ValidationError(
                        f"Agent '{agent.name}' declared an output schema but "
                        f"the SDK returned structured_output of unexpected "
                        f"type {type(structured_output).__name__}: "
                        f"{str(structured_output)[:200]!r}",
                        suggestion=(
                            "Pin or upgrade claude-agent-sdk to a compatible "
                            "version, or remove the `output:` schema."
                        ),
                    )
                content = {"response": str(structured_output)}
        elif agent.output:
            combined = "\n".join(content_parts)
            try:
                content = json.loads(combined)
            except json.JSONDecodeError as e:
                if not partial:
                    raise ValidationError(
                        f"Agent '{agent.name}' declared an output schema but "
                        f"returned non-JSON text: {combined[:200]!r}",
                        suggestion=(
                            "Ensure the prompt instructs the model to emit "
                            "JSON matching the declared `output:` fields, "
                            "or remove the `output:` schema."
                        ),
                    ) from e
                content = {"response": combined}
        else:
            content = {"response": "\n".join(content_parts)}

        total = input_tokens + output_tokens
        return AgentOutput(
            content=content,
            raw_response=structured_output or "\n".join(content_parts),
            tokens_used=total if total else None,
            input_tokens=input_tokens or None,
            output_tokens=output_tokens or None,
            model=model,
            partial=partial,
            session_id=session_id,
        )


def _log_event_verbose(event_type: str, data: dict[str, Any], full_mode: bool) -> None:
    """Pretty-print an SDK event to the verbose console (stderr) and log file.

    ``execute()`` only calls this helper when its own CLI import succeeded,
    so the ``try/except ImportError`` around ``_file_console`` is belt-and-
    braces — kept in case a caller invokes the helper directly without
    going through ``execute()``.
    """
    from rich.console import Console
    from rich.text import Text

    try:
        from conductor.cli.run import _file_console
    except ImportError:
        _file_console = None

    console = Console(stderr=True, highlight=False)

    def _print(renderable: Any) -> None:
        console.print(renderable)
        if _file_console is not None:
            _file_console.print(renderable)

    if event_type == "agent_tool_start":
        tool_name = data.get("tool_name", "unknown")
        text = Text()
        text.append("    ├─ ", style="dim")
        text.append("🔧 ", style="")
        text.append(str(tool_name), style="cyan bold")
        _print(text)

        if full_mode:
            args = data.get("arguments")
            if args:
                args_str = str(args)
                args_preview = (
                    args_str[:_VERBOSE_ARG_PREVIEW_LEN] + "..."
                    if len(args_str) > _VERBOSE_ARG_PREVIEW_LEN
                    else args_str
                )
                arg_text = Text()
                arg_text.append("    │     ", style="dim")
                arg_text.append("args: ", style="dim italic")
                arg_text.append(args_preview, style="dim")
                _print(arg_text)

    elif event_type == "agent_tool_complete":
        tool_name = data.get("tool_name")
        if tool_name:
            text = Text()
            text.append("    │  ", style="dim")
            text.append("✓ ", style="green")
            text.append(str(tool_name), style="dim")
            _print(text)

        if full_mode:
            result = data.get("result")
            if result:
                result_str = str(result)
                result_preview = (
                    result_str[:_VERBOSE_RESULT_PREVIEW_LEN] + "..."
                    if len(result_str) > _VERBOSE_RESULT_PREVIEW_LEN
                    else result_str
                )
                result_text = Text()
                result_text.append("    │     ", style="dim")
                result_text.append("result: ", style="dim italic")
                result_text.append(result_preview, style="dim")
                _print(result_text)

    elif event_type == "agent_reasoning":
        if full_mode:
            reasoning = data.get("content", "")
            if reasoning:
                display = (
                    reasoning[:_REASONING_PREVIEW_LEN] + "..."
                    if len(reasoning) > _REASONING_PREVIEW_LEN
                    else reasoning
                )
                text = Text()
                text.append("    │  ", style="dim")
                text.append("💭 ", style="")
                text.append(display.replace("\n", " "), style="italic dim")
                _print(text)


def _safe_callback(callback: EventCallback, event_type: str, data: dict[str, Any]) -> None:
    try:
        callback(event_type, data)
    except Exception:
        logger.debug("Error in event_callback for %s", event_type, exc_info=True)


def _classify_error_suggestion(exc: BaseException) -> str:
    """Build a remediation hint tailored to the kind of failure observed.

    Inspects the exception class hierarchy and message text to provide an
    actionable hint per failure mode (CLI missing, auth, rate limit,
    network, parse, generic). A single generic suggestion would be
    actively misleading for most failures.
    """
    cls = type(exc).__name__
    msg = str(exc).lower()

    if cls == "CLINotFoundError":
        return (
            "The `claude` CLI is not installed or not on PATH. Install it from "
            "https://docs.anthropic.com/claude/docs/claude-code and verify with `claude --version`."
        )
    if cls == "CLIConnectionError":
        return (
            "Could not connect to the `claude` CLI. Check that the binary is "
            "executable and that no firewall is blocking its spawned subprocess."
        )
    if cls in ("CLIJSONDecodeError", "MessageParseError"):
        return (
            "The Claude Agent SDK returned a malformed response. This usually "
            "indicates an SDK version mismatch — try upgrading "
            "`claude-agent-sdk` and the `claude` CLI to compatible versions."
        )
    if cls == "ProcessError":
        # Authentication and rate-limit failures surface as ProcessError with
        # a non-zero exit code; differentiate by stderr content where possible.
        if "auth" in msg or "api key" in msg or "unauthorized" in msg or "401" in msg:
            return (
                "Authentication failed. Verify `ANTHROPIC_API_KEY` is set and "
                "valid, or run `claude login` to refresh credentials."
            )
        if "rate" in msg or "429" in msg or "quota" in msg:
            return (
                "Rate-limited or quota exceeded. Retry after the cooldown, or "
                "lower the workflow's concurrency / iteration count."
            )
        if "network" in msg or "connection" in msg or "timeout" in msg:
            return (
                "Network connectivity issue reaching the Anthropic API. Check "
                "your internet connection and any proxy / firewall settings."
            )
        return (
            "The `claude` CLI subprocess failed. Inspect the error output "
            "above for the underlying cause."
        )

    # Generic fallback — only reached for non-SDK exception classes that
    # somehow propagated up. Keep the original advice as a last resort.
    return "Check that the `claude` CLI is installed and accessible."


def _is_retryable_exception(exc: BaseException) -> bool:
    """Classify an SDK exception as retryable based on type and message.

    Retryable conditions (transient, may succeed on a second attempt):
    network failures, rate limits, server-side 5xx, connection drops.

    Non-retryable: auth (401/403), bad request (400), malformed responses,
    missing CLI, unrecognized errors.
    """
    cls = type(exc).__name__
    msg = str(exc).lower()

    if cls in ("CLIJSONDecodeError", "MessageParseError", "CLINotFoundError"):
        return False

    if cls == "CLIConnectionError":
        # Connection drops to a local subprocess — often transient.
        return True

    if cls == "ProcessError":
        if "auth" in msg or "401" in msg or "403" in msg or "unauthorized" in msg:
            return False
        if "rate" in msg or "429" in msg or "quota" in msg or "overload" in msg:
            return True
        if "500" in msg or "502" in msg or "503" in msg or "504" in msg:
            return True
        return bool("network" in msg or "connection" in msg or "timeout" in msg)

    return False


def _is_retryable_result(message: Any) -> bool:
    """Classify a ResultMessage(is_error=True) as retryable.

    Inspects ``stop_reason``, ``api_error_status``, and the accumulated
    error text. Mirrors :func:`_is_retryable_exception` semantics:
    rate limits and 5xx are retryable; auth and bad requests are not.
    """
    status = getattr(message, "api_error_status", None)
    if isinstance(status, int):
        if status in (401, 403, 400):
            return False
        if status == 429 or 500 <= status < 600:
            return True

    stop_reason = getattr(message, "stop_reason", None)
    if isinstance(stop_reason, str):
        sr = stop_reason.lower()
        if sr in ("rate_limit", "overloaded", "overload", "server_error"):
            return True
        if sr in ("max_tokens", "max_turns", "stop_sequence", "tool_use", "end_turn"):
            # These are normal completion signals, not transient errors.
            # If is_error=True with one of these stop reasons, it's a logic
            # error in the agent — retry won't help.
            return False

    # Fall back to string inspection of the accumulated error text.
    text = " ".join(
        str(p)
        for p in (
            getattr(message, "errors", None) or [],
            getattr(message, "result", None) or "",
            stop_reason or "",
        )
        if p
    ).lower()
    if "rate" in text or "429" in text or "quota" in text or "overload" in text:
        return True
    if "500" in text or "502" in text or "503" in text or "504" in text:
        return True
    return bool("network" in text or "connection" in text or "timeout" in text)
