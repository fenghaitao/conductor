"""Codex provider — drives a local Codex app-server via the ``openai-codex`` SDK.

The SDK controls a local Codex app-server over JSON-RPC. Unlike
:mod:`conductor.providers.openai`, which speaks Chat Completions through the
shared Pydantic AI runner, this provider delegates the whole agentic loop —
tool use, sandboxing, approvals — to Codex itself, in the same spirit as
:mod:`conductor.providers.claude_agent_sdk`.

Two structural facts about Codex shape everything here:

* **There is no tool allowlist.** ``thread_start`` takes no ``tools``
  parameter and neither does ``run``/``turn``. Access is scoped by
  ``Sandbox`` (read-only / workspace-write / full-access) and
  ``ApprovalMode``, not by an enumerated list. So
  ``workflow_tools_passthrough`` is ``False`` and a per-agent ``tools:``
  allowlist is refused rather than silently dropped.
* **Structured output is constrained, not guaranteed.** ``output_schema``
  is documented as constraining the final assistant message, but there is
  no strictness guarantee and no typed schema-violation error — a
  violation arrives as wrong-shaped *text*. ``final_response`` is a plain
  ``str``; nothing is pre-parsed for us (weaker than claude-agent-sdk,
  which hands back an already-parsed ``structured_output``). So the
  in-session recovery loop required by the parity rule is mandatory here,
  and the capability is declared ``prompt_injection`` to stay honest.
"""

from __future__ import annotations

import asyncio
import json
import logging
import tempfile
from copy import deepcopy
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from conductor.exceptions import ProviderError, ValidationError
from conductor.executor.output import parse_json_output, validate_output
from conductor.providers._event_format import emit_parse_recovery_event
from conductor.providers._output_shape import normalize_agent_output
from conductor.providers._recovery_prompt import build_parse_recovery_prompt
from conductor.providers._schema import SchemaDepthError, build_json_schema_properties
from conductor.providers.base import AgentOutput, AgentProvider, EventCallback
from conductor.providers.capabilities import ProviderCapabilities
from conductor.providers.codex_backend import (
    backend_environment,
    backend_label,
    backend_settings,
    config_overrides,
    default_model,
    guard_startup,
    resolve_backend,
)
from conductor.providers.reasoning import ReasoningEffort, resolve_reasoning_effort

if TYPE_CHECKING:
    from conductor.config.schema import AgentDef, OutputField

try:
    from openai_codex import (  # ty: ignore[unresolved-import]
        ApprovalMode,
        AsyncCodex,
        CodexConfig,
        Sandbox,
        TextInput,
    )

    CODEX_SDK_AVAILABLE = True
except ImportError:  # pragma: no cover - exercised via the availability flag
    CODEX_SDK_AVAILABLE = False
    AsyncCodex: Any = None
    CodexConfig: Any = None
    Sandbox: Any = None
    ApprovalMode: Any = None
    TextInput: Any = None

logger = logging.getLogger(__name__)

_MAX_SCHEMA_DEPTH: Final[int] = 10
_MAX_PARSE_RECOVERY_ATTEMPTS: Final[int] = 2

_DEFAULT_REASONING_EFFORT: Final[str] = "high"
"""Effort used when neither the agent nor the workflow names one.

Deliberately not Codex's own default. ``gpt-5.6-sol`` defaults to ``low``,
which suits an interactive session where a human reacts to a shallow answer;
a workflow step has no such reader, and its output is usually consumed by a
route or a downstream agent that cannot tell an under-reasoned answer from a
considered one.
"""

# Codex's ``ReasoningEffort`` enum names none/minimal/low/medium/high/xhigh,
# but it is deliberately OPEN: its ``_missing_`` hook mints a member for any
# non-empty string, and the app-server is the real authority on what a given
# model accepts. Every Conductor level maps straight through.
#
# Support is per MODEL, not per provider: ``gpt-5.6-luna`` tops out at
# ``xhigh``. Conductor does not consult ``models()`` to check that pairing,
# so an unsupported effort surfaces as an app-server error rather than a
# validate-time one.
_EFFORT_MAP: Final[dict[str, str]] = {
    "low": "low",
    "medium": "medium",
    "high": "high",
    "xhigh": "xhigh",
}

# ThreadItem types that represent a tool the model invoked. Codex reports
# these as items rather than as a tool-call channel, so they are mapped onto
# Conductor's ``agent_tool_*`` pair to keep the dashboard, JSONL log and
# console subscriber consistent with every other provider.
_TOOL_ITEM_TYPES: Final[frozenset[str]] = frozenset(
    {
        "commandExecution",
        "fileChange",
        "mcpToolCall",
        "webSearch",
        "imageGeneration",
        "imageView",
        "dynamicToolCall",
        "collabAgentToolCall",
    }
)


def _describe_tool_item(kind: str, payload: Any) -> tuple[str, str, str]:
    """Render a tool item as ``(tool_name, arguments, result)``.

    Codex reports each tool as its own item *type* with its own field for
    "what was invoked" — a shell command, an MCP ``server``/``tool`` pair, a
    search query — so a single generic read would surface the item type and
    throw the useful half away. The names chosen here are the vocabulary a
    reader already knows (``shell``, ``apply_patch``, ``web_search``) rather
    than the wire discriminators.

    ``tool_name`` is the key every other provider emits and the one the
    console subscriber and dashboard read; sending ``tool`` instead renders
    as "unknown".
    """
    status = str(getattr(payload, "status", "") or "")
    if kind == "commandExecution":
        return (
            "shell",
            str(getattr(payload, "command", "") or ""),
            str(getattr(payload, "aggregated_output", None) or status),
        )
    if kind == "mcpToolCall":
        server = str(getattr(payload, "server", "") or "")
        tool = str(getattr(payload, "tool", "") or kind)
        error = getattr(payload, "error", None)
        return (
            f"{server}/{tool}" if server else tool,
            str(getattr(payload, "arguments", "") or ""),
            str(getattr(error, "message", None) or status),
        )
    if kind == "fileChange":
        changes = getattr(payload, "changes", None) or []
        return ("apply_patch", f"{len(changes)} file(s)", status)
    if kind == "webSearch":
        return ("web_search", str(getattr(payload, "query", "") or ""), status)
    return (kind, "", status)


@dataclass(slots=True)
class _TurnOutcome:
    """What one Codex turn produced, collected from its notification stream."""

    final_response: str | None
    status: str
    error: Any
    usage: Any
    interrupted: bool


def _thread_id(thread: Any) -> str | None:
    """The thread's id as a string, or None when the SDK reports none."""
    thread_id = getattr(thread, "id", None)
    return str(thread_id) if thread_id else None


def _final_response_from_items(items: list[Any]) -> str | None:
    """Pick the turn's final assistant message.

    Mirrors the SDK's own rule: a message explicitly phased as the final
    answer wins outright; otherwise the last phase-less message stands. Codex
    emits intermediate assistant messages during a turn, so taking simply the
    last one would return a progress note instead of the answer.
    """
    fallback: str | None = None
    for item in reversed(items):
        payload = _item_payload(item)
        if _item_type(item) != "agentMessage":
            continue
        phase = getattr(payload, "phase", None)
        phase_name = getattr(phase, "value", phase)
        if phase_name == "finalAnswer" or phase_name == "final_answer":
            return getattr(payload, "text", None)
        if phase is None and fallback is None:
            fallback = getattr(payload, "text", None)
    return fallback


def _item_type(item: Any) -> str:
    """Return a ThreadItem's discriminator, unwrapping a pydantic root model."""
    inner = getattr(item, "root", item)
    return str(getattr(inner, "type", "") or "")


def _item_payload(item: Any) -> Any:
    """Unwrap a ThreadItem to the concrete model carrying its fields."""
    return getattr(item, "root", item)


class CodexProvider(AgentProvider):
    """Runs agents through a local Codex app-server."""

    CAPABILITIES = ProviderCapabilities(
        tier="experimental",
        # Codex speaks MCP, but Conductor does not translate
        # ``runtime.mcp_servers`` into its config shape -- a workflow's
        # declared servers are NOT forwarded. This flag means "the configured
        # set is forwarded" (``aca`` declares ``True`` because its runner
        # attaches every one), so ``True`` here would be a lie. Servers reach
        # Codex only through Codex's own configuration.
        mcp_tools=False,
        # There is no tool allowlist surface to pass one through to. See the
        # module docstring: access is sandbox-scoped, not enumerated.
        workflow_tools_passthrough=False,
        # Turn notifications arrive incrementally over the JSON-RPC stream.
        streaming_events=True,
        # ``reasoning`` items and the ReasoningTextDelta notifications are
        # forwarded as ``agent_reasoning``.
        agent_reasoning_events=True,
        # All four Conductor levels reach Codex -- see ``_EFFORT_MAP``.
        reasoning_effort=("low", "medium", "high", "xhigh"),
        # ``output_schema`` constrains the final message but carries no
        # strictness guarantee and no typed violation error, and the result
        # arrives as an unparsed string. Follow-on parsing plus the recovery
        # loop is what actually enforces the schema -- so declare the honest
        # weaker value, matching the identical call ``claude-agent-sdk``
        # makes about its own native ``output_format``.
        structured_output="prompt_injection",
        # ``AsyncTurnHandle.interrupt()`` cancels the in-flight turn.
        interrupt=True,
        # No native wall-clock cap; enforced by a local asyncio deadline.
        max_session_seconds=True,
        # Threads persist server-side and ``thread_resume`` reattaches to one,
        # so a checkpointed thread id genuinely continues its conversation.
        checkpoint_resume=True,
        usage_tracking=True,
        # Each execution owns its own thread; the id map is a plain dict
        # mutated only from the event loop.
        concurrent_safe=True,
        upstream_pin="openai-codex>=0.174.0,<0.175",
        maintainer="unassigned (experimental)",
    )

    def __init__(
        self,
        model: str | None = None,
        max_session_seconds: float | None = None,
        sandbox: str | None = None,
        approval_mode: str | None = None,
        default_reasoning_effort: ReasoningEffort | None = None,
        backend: str | None = None,
        checkpoint_state: dict[str, Any] | None = None,
        **_ignored: Any,
    ) -> None:
        """Construct the provider.

        Args:
            model: Default model for every agent that does not name one.
            max_session_seconds: Default wall-clock budget for agent turns.
            sandbox: Codex sandbox preset (``read-only`` /
                ``workspace-write`` / ``full-access``). Defaults to Codex's
                own configured default when omitted.
            approval_mode: ``deny_all`` or ``auto_review``. Defaults to
                ``deny_all`` -- an unattended workflow has nobody to answer
                an approval prompt, so requesting review would hang.
            default_reasoning_effort: Workflow-wide ``reasoning.effort``
                default, from ``runtime.default_reasoning_effort``. Falls
                back to :data:`_DEFAULT_REASONING_EFFORT`.
            backend: Explicit ``native``, ``copilot`` or ``cth-gemini``
                backend. When omitted, uses CONDUCTOR_CODEX_BACKEND (default
                ``native``).
            checkpoint_state: Saved public backend settings. These take
                precedence over ambient environment on checkpoint resume.
            **_ignored: Runtime fields other providers accept that Codex has
                no equivalent for (e.g. ``temperature``). Swallowed so the
                factory can pass a uniform kwarg set.

        Raises:
            ProviderError: If the ``openai-codex`` package is not installed
                or a preset name is not recognised.
        """
        if not CODEX_SDK_AVAILABLE:
            raise ProviderError(
                "The 'openai-codex' package is required for the codex provider "
                "but is not installed.",
                suggestion="Install it with: uv add 'openai-codex>=0.174.0,<0.175'",
            )

        if checkpoint_state is not None:
            settings = checkpoint_state.get("backend_settings")
            if not isinstance(settings, dict):
                raise ProviderError("Codex checkpoint is missing public backend settings")
            try:
                backend_environment(settings)  # Refuse route or catalog drift before startup.
                self._backend = resolve_backend(settings["backend"])
            except (KeyError, TypeError, ValueError) as exc:
                raise ProviderError("Invalid Codex checkpoint backend settings") from exc
            if backend is not None and backend != self._backend:
                raise ProviderError("Requested Codex backend conflicts with the checkpoint")
            self._backend_settings = deepcopy(settings)
        else:
            self._backend = resolve_backend(backend)
            self._backend_settings = backend_settings(self._backend)
        self._model = model or default_model(self._backend)
        # Routed (non-native) backends attest this provider on every thread.
        self._routed = self._backend != "native"
        self._model_provider = self._backend_settings.get("model_provider")
        self._label = backend_label(self._backend)
        self._max_session_seconds = max_session_seconds
        self._default_reasoning_effort = default_reasoning_effort
        self._sandbox = self._coerce_sandbox(sandbox)
        self._approval_mode = self._coerce_approval_mode(approval_mode)

        self._client: Any = None
        self._start_lock = asyncio.Lock()
        # agent name -> Codex thread id, exported for checkpoints.
        self._thread_ids: dict[str, str] = {}
        self._restored_thread_ids: dict[str, str] = {}

    def get_checkpoint_state(self) -> dict[str, dict[str, Any]]:
        """Keep backend selection and catalog digest durable without credentials."""
        return {"codex": {"backend_settings": deepcopy(self._backend_settings)}}

    @staticmethod
    def _coerce_sandbox(value: str | None) -> Any:
        """Map a configured sandbox name onto the SDK enum."""
        if value is None:
            return None
        try:
            return Sandbox(value)  # ty: ignore[call-non-callable]
        except ValueError as exc:
            allowed = ", ".join(preset.value for preset in Sandbox)  # ty: ignore[not-iterable]
            raise ProviderError(
                f"Unknown Codex sandbox preset {value!r}.",
                suggestion=f"Use one of: {allowed}.",
            ) from exc

    @staticmethod
    def _coerce_approval_mode(value: str | None) -> Any:
        """Map a configured approval mode onto the SDK enum.

        Defaults to ``deny_all``. A Conductor run is unattended, so
        ``auto_review`` -- the SDK's own default -- would route an escalation
        to a reviewer who is not there and stall the turn.
        """
        if value is None:
            return ApprovalMode.deny_all  # ty: ignore[possibly-missing-attribute]
        try:
            return ApprovalMode(value)  # ty: ignore[call-non-callable]
        except ValueError as exc:
            allowed = ", ".join(mode.value for mode in ApprovalMode)  # ty: ignore[not-iterable]
            raise ProviderError(
                f"Unknown Codex approval mode {value!r}.",
                suggestion=f"Use one of: {allowed}.",
            ) from exc

    @staticmethod
    def _resolve_cwd(agent: AgentDef) -> str | None:
        """Return the working directory for this agent's thread.

        ``agent.working_dir`` has already been rendered, absolutised and
        existence-checked by ``AgentExecutor._resolve_agent_working_dir``, so
        it is passed verbatim -- re-resolving here would collapse the symlink
        aliases the executor preserves on purpose. ``None`` lets Codex use its
        own default rather than pinning the process cwd, which may not be the
        project the workflow is about.
        """
        return getattr(agent, "working_dir", None)

    async def _ensure_client(self) -> Any:
        """Start the app-server connection once, under a lock."""
        if self._client is not None:
            return self._client
        async with self._start_lock:
            if self._client is not None:
                return self._client
            config = (
                CodexConfig(  # ty: ignore[call-non-callable]
                    config_overrides=config_overrides(self._backend_settings),
                )
                if self._backend == "native"
                else CodexConfig(  # ty: ignore[call-non-callable]
                    config_overrides=config_overrides(self._backend_settings),
                    env=backend_environment(self._backend_settings),
                )
            )
            client = AsyncCodex(config)  # ty: ignore[call-non-callable]
            if self._routed:
                guard_startup(client, config)
            try:
                # ``AsyncCodex`` initializes lazily and exposes no ``start()``;
                # the SDK documents context entry as the standard path because
                # it pairs startup with shutdown. We drive ``__aenter__``
                # directly since the client's lifetime spans many ``execute``
                # calls and cannot sit inside a single ``async with``.
                await client.__aenter__()
            except BaseException as exc:
                # Cancellation also abandons startup. The SDK offloads its
                # initialize read to an executor; closing this local client
                # releases that read even before self._client is assigned.
                try:
                    await asyncio.wait_for(client.close(), timeout=10)
                except Exception:
                    logger.debug("Partially started Codex client close failed", exc_info=True)
                if not isinstance(exc, Exception):
                    raise
                raise ProviderError(
                    f"Could not start the Codex app-server: {exc}",
                    suggestion=(
                        "Check that the bundled `codex` binary is runnable and "
                        "that the requested backend is reachable "
                        "(routed backends do not use `codex login`)."
                    ),
                ) from exc
            self._client = client
            return client

    async def validate_connection(self) -> bool:
        """Validate the requested route, not a possibly unrelated ChatGPT login."""
        try:
            client = await self._ensure_client()
            if self._routed:
                # A catalog or an existing ChatGPT account is not an entitlement
                # check. Never inherit workflow write authority or consume a
                # restored agent session for this disposable inference probe.
                sandbox = self._coerce_sandbox("read-only")
                with tempfile.TemporaryDirectory(prefix="conductor-codex-probe-") as cwd:
                    probe = await client.thread_start(
                        model=self._model,
                        model_provider=self._model_provider,
                        sandbox=sandbox,
                        approval_mode=self._coerce_approval_mode("deny_all"),
                        cwd=cwd,
                        ephemeral=True,
                    )
                    await self._verify_backend(probe, self._model)
                    result = await self._run_turn(
                        probe,
                        self._build_turn_input("Reply only OK. Do not use tools."),
                        output_schema=None,
                        effort="low",
                        model=self._model,
                        interrupt_signal=None,
                        event_callback=None,
                        cwd=cwd,
                        sandbox=sandbox,
                    )
                    if not result.status.endswith("completed") or not result.final_response:
                        message = getattr(result.error, "message", None) or result.status
                        raise ProviderError(
                            f"{self._label} inference connection check failed: {message}"
                        )
                    await self._verify_backend(probe, self._model)
            else:
                await client.account()
        except ProviderError:
            raise
        except Exception as exc:
            raise ProviderError(
                f"Codex connection check failed: {exc}",
                suggestion="Check the requested backend credentials and connectivity, then retry.",
            ) from exc
        return True

    async def close(self) -> None:
        """Shut the app-server connection down."""
        if self._client is None:
            return
        client, self._client = self._client, None
        try:
            await client.close()
        except Exception:  # pragma: no cover - shutdown is best-effort
            logger.debug("Codex client close failed", exc_info=True)

    def get_session_ids(self) -> dict[str, str]:
        """Return checkpointable thread ids, namespaced by provider.

        Duck-typed hook the engine calls when writing a checkpoint, mirroring
        the Copilot and claude-agent-sdk hooks of the same name. Restored ids
        are re-exported alongside ones recorded this run so a checkpoint taken
        before a keyed agent runs again does not drop them.
        """
        return {**self._restored_thread_ids, **self._thread_ids}

    def get_active_session_ids(self) -> dict[str, str]:
        """Return only the thread ids recorded this run.

        The registry keeps restored ids itself. Re-exporting them there would
        claim other providers' agents, and conflict as soon as one of those
        providers starts a fresh session on resume.
        """
        return dict(self._thread_ids)

    def set_resume_session_ids(self, session_ids: dict[str, str]) -> None:
        """Restore thread ids from a checkpoint, ignoring other providers' keys."""
        self._restored_thread_ids = dict(session_ids or {})

    def _build_output_schema(self, output: dict[str, OutputField]) -> dict[str, Any]:
        """Build the JSON Schema document passed as ``output_schema``.

        Codex takes a bare JSON Schema, unlike the claude-agent-sdk which
        wants it wrapped in ``{"type": "json_schema", "schema": ...}``.
        """
        try:
            properties = build_json_schema_properties(output, depth=0, max_depth=_MAX_SCHEMA_DEPTH)
        except SchemaDepthError as exc:
            raise ProviderError(
                f"Output schema nesting exceeds {_MAX_SCHEMA_DEPTH} levels"
            ) from exc
        return {
            "type": "object",
            "properties": properties,
            "required": list(output.keys()),
            "additionalProperties": False,
        }

    def _resolve_effort(self, agent: AgentDef) -> str | None:
        """Translate Conductor's reasoning effort to Codex's enum value.

        Precedence is per-agent ``reasoning.effort``, then the workflow's
        ``runtime.default_reasoning_effort``, then this provider's own
        :data:`_DEFAULT_REASONING_EFFORT`. The last rung is why this returns
        a value where the other providers return ``None``: sending nothing
        lets Codex apply the *model's* default, which is ``low`` on
        ``gpt-5.6-sol`` and too shallow for the multi-step work a workflow
        step usually is.

        Raises:
            ValidationError: If the effort is not one Conductor defines.
                Checked here as well as statically because ``conductor run``
                never calls the cross-reference validator, and because an
                effort that only resolves after Jinja rendering is invisible
                until now.
        """
        effort = resolve_reasoning_effort(agent, self._default_reasoning_effort)
        if effort is None:
            effort = _DEFAULT_REASONING_EFFORT
        mapped = _EFFORT_MAP.get(str(effort))
        if mapped is None:
            raise ValidationError(
                f"Agent '{agent.name}' requests reasoning effort {effort!r}, "
                "which the codex provider does not recognise.",
                suggestion=(
                    "Use one of: low, medium, high, xhigh. Not every "
                    "model accepts every level — `codex models` lists the "
                    "efforts each one supports."
                ),
            )
        return mapped

    def _reject_tool_allowlist(self, tools: list[str] | None, agent: AgentDef) -> None:
        """Refuse a per-agent ``tools:`` allowlist.

        The ``tools`` argument is the executor's *resolved* list, which erases
        the omitted-vs-explicit distinction whenever the workflow declares no
        workflow-level tools. We therefore consult the raw ``agent.tools``
        field -- the same approach ``claude_agent_sdk._resolve_tool_config``
        takes, and the reason porting the executor-side fix is unnecessary
        here.

        Codex has no allowlist surface at all, so unlike claude-agent-sdk
        there is no meaningful ``tools: []`` either: every turn runs with the
        sandbox's tools, and the nearest expression of "none" is
        ``Sandbox.read_only``, which is a different promise and would be a lie
        to present as equivalent.

        Known gap: ``config/validator.py`` only refuses ``tools: []`` for a
        non-passthrough provider when ``mcp_tools`` is set *and* the workflow
        declares ``mcp_servers`` -- neither holds for Codex -- so a workflow
        using ``tools: []`` passes ``conductor validate`` and is refused here
        instead. Closing that needs a validator branch for "cannot honor an
        empty allowlist either", which is a capability distinction the
        descriptor does not currently draw.
        """
        if agent.tools is None:
            return
        raise ProviderError(
            f"Agent '{agent.name}' declares tools={agent.tools!r}, but the codex "
            "provider has no tool allowlist to apply it to -- Codex scopes tool "
            "access by sandbox, not by an enumerated list.",
            suggestion=(
                "Remove the 'tools:' field and restrict the agent with the "
                "provider's `sandbox` setting (read-only / workspace-write / "
                "full-access) instead."
            ),
        )

    def _build_turn_input(self, prompt: str) -> Any:
        """Assemble the turn input."""
        return [TextInput(text=prompt)]  # ty: ignore[call-non-callable]

    def _emit_item_events(self, item: Any, event_callback: EventCallback | None) -> None:
        """Forward a completed ThreadItem as the matching Conductor event."""
        if event_callback is None:
            return
        kind = _item_type(item)
        payload = _item_payload(item)
        if kind == "agentMessage":
            text = getattr(payload, "text", "")
            if text:
                self._safe_emit(event_callback, "agent_message", {"content": text})
        elif kind == "reasoning":
            text = getattr(payload, "text", None) or getattr(payload, "summary", "")
            if text:
                self._safe_emit(event_callback, "agent_reasoning", {"content": str(text)})
        elif kind in _TOOL_ITEM_TYPES:
            name, arguments, result = _describe_tool_item(kind, payload)
            self._safe_emit(
                event_callback,
                "agent_tool_start",
                {"tool_name": name, "arguments": arguments},
            )
            self._safe_emit(
                event_callback,
                "agent_tool_complete",
                {"tool_name": name, "result": result},
            )

    @staticmethod
    def _safe_emit(event_callback: EventCallback, event_type: str, data: dict[str, Any]) -> None:
        """Emit an event, swallowing subscriber errors.

        A dashboard subscriber raising must not abort the agent's turn.
        """
        try:
            event_callback(event_type, data)
        except Exception:  # pragma: no cover - defensive
            logger.debug("Codex event subscriber failed for %s", event_type, exc_info=True)

    async def _run_turn(
        self,
        thread: Any,
        turn_input: Any,
        *,
        output_schema: dict[str, Any] | None,
        effort: str | None,
        model: str | None,
        interrupt_signal: asyncio.Event | None,
        event_callback: EventCallback | None,
        cwd: str | None = None,
        sandbox: Any = None,
        max_session_seconds: float | None = None,
        deadline: float | None = None,
    ) -> _TurnOutcome:
        """Start one turn, then stream and collect it in a **single** pass.

        Agent execution passes a shared absolute ``deadline`` across turns.
        Standalone turns (connection probes) use the provider's limit.

        The stream is consumed exactly once. ``AsyncTurnHandle.run()`` is
        deliberately not called afterwards: it opens ``stream()`` again, and a
        turn's notifications are delivered once, so draining the stream here
        and then awaiting ``run()`` waits forever for events that have already
        been consumed. Collection therefore mirrors the SDK's own
        ``_collect_async_turn_result`` rather than delegating to it -- that
        helper is private, and reaching into it would couple us to an
        underscore-prefixed symbol for the sake of a dozen lines.
        """
        kwargs: dict[str, Any] = {}
        if output_schema is not None:
            kwargs["output_schema"] = output_schema
        if effort is not None:
            kwargs["effort"] = effort
        if model is not None:
            kwargs["model"] = model
        if sandbox is not None:
            kwargs["sandbox"] = sandbox
        elif self._sandbox is not None:
            kwargs["sandbox"] = self._sandbox
        if cwd is not None:
            kwargs["cwd"] = cwd

        loop = asyncio.get_running_loop()
        limit = self._max_session_seconds if max_session_seconds is None else max_session_seconds
        if deadline is None and limit is not None:
            deadline = loop.time() + limit

        handle: Any = None
        items: list[Any] = []
        usage: Any = None
        completed: Any = None
        interrupted = False
        timeout = asyncio.timeout_at(deadline)

        try:
            # Do not dispatch another paid turn after the shared budget expires.
            if deadline is not None and loop.time() >= deadline:
                raise ProviderError(f"Codex session exceeded max_session_seconds ({limit}s).")
            async with timeout:
                await self._verify_backend(thread, model)
                if deadline is not None and loop.time() >= deadline:
                    raise TimeoutError
                handle = await thread.turn(turn_input, **kwargs)
                turn_id = getattr(handle, "id", None)
                # The thread id is the rollout's id under CODEX_HOME/sessions. It is
                # on every turn start, so a run killed mid-turn still names its
                # transcript for session collection.
                session_id = _thread_id(thread)

                if event_callback is not None:
                    self._safe_emit(
                        event_callback,
                        "agent_turn_start",
                        {"turn": "awaiting_model", "session_id": session_id},
                    )

                async for notification in handle.stream():
                    payload = getattr(notification, "payload", notification)
                    name = type(payload).__name__
                    if (
                        self._routed
                        and name == "ModelReroutedNotification"
                        and self._for_turn(payload, turn_id)
                        and getattr(payload, "to_model", None) != model
                    ):
                        await self._interrupt(handle)
                        raise ProviderError(
                            f"{self._label} model rerouted to "
                            f"{getattr(payload, 'to_model', None)!r}; "
                            f"expected {model!r}. Refusing model fallback."
                        )
                    if name == "ItemCompletedNotification" and self._for_turn(payload, turn_id):
                        items.append(getattr(payload, "item", None))
                    elif name == "ThreadTokenUsageUpdatedNotification" and self._for_turn(
                        payload, turn_id
                    ):
                        usage = getattr(payload, "token_usage", None)
                    elif name == "TurnCompletedNotification":
                        completed = getattr(payload, "turn", None)

                    self._dispatch_notification(notification, event_callback, session_id)

                    # Checked *after* collecting the notification, not before: an
                    # interrupt should keep the text that already arrived rather
                    # than discard the message it raced. This is the same
                    # "between messages" granularity claude-agent-sdk offers.
                    if interrupt_signal is not None and interrupt_signal.is_set():
                        await self._interrupt(handle)
                        interrupted = True
                        break

                    # A buffered stream may yield without suspending the event loop.
                    if deadline is not None and loop.time() >= deadline:
                        raise TimeoutError

                await self._verify_backend(thread, model)
        except TimeoutError as exc:
            if not timeout.expired() and (deadline is None or loop.time() < deadline):
                raise ProviderError(f"Codex turn failed: {exc}") from exc
            if handle is not None:
                # Cancellation of the local stream alone does not stop the server.
                try:
                    async with asyncio.timeout(5.0):
                        await self._interrupt(handle)
                except TimeoutError:
                    logger.warning("Codex turn interrupt timed out")
            raise ProviderError(f"Codex session exceeded max_session_seconds ({limit}s).") from exc
        except ProviderError:
            raise
        except Exception as exc:
            raise ProviderError(f"Codex turn failed: {exc}") from exc

        status = str(getattr(completed, "status", "") or "")
        return _TurnOutcome(
            final_response=_final_response_from_items(items),
            status=status,
            error=getattr(completed, "error", None),
            usage=usage,
            interrupted=interrupted or status.endswith("interrupted"),
        )

    @staticmethod
    def _for_turn(payload: Any, turn_id: str | None) -> bool:
        """Whether a notification belongs to the turn we started.

        One client can stream several turns concurrently, so an unfiltered
        read would fold a sibling for-each branch's items into this result.
        A handle that reports no id degrades to accepting everything, which
        is what the single-turn case already is.
        """
        if turn_id is None:
            return True
        return getattr(payload, "turn_id", turn_id) == turn_id

    @staticmethod
    async def _interrupt(handle: Any) -> None:
        """Interrupt an in-flight turn, best effort."""
        try:
            await handle.interrupt()
        except Exception:  # pragma: no cover - interrupt is best-effort
            logger.debug("Codex turn interrupt failed", exc_info=True)

    def _dispatch_notification(
        self,
        notification: Any,
        event_callback: EventCallback | None,
        session_id: str | None = None,
    ) -> None:
        """Map one streamed notification onto Conductor's event vocabulary."""
        if event_callback is None:
            return
        payload = getattr(notification, "payload", notification)
        name = type(payload).__name__

        if name == "TurnStartedNotification":
            self._safe_emit(
                event_callback, "agent_turn_start", {"turn": 1, "session_id": session_id}
            )
        elif name == "AgentMessageDeltaNotification":
            delta = getattr(payload, "delta", "") or ""
            if delta:
                self._safe_emit(event_callback, "agent_message", {"content": delta})
        elif name in ("ReasoningTextDeltaNotification", "ReasoningSummaryTextDeltaNotification"):
            delta = getattr(payload, "delta", "") or ""
            if delta:
                self._safe_emit(event_callback, "agent_reasoning", {"content": delta})
        elif name == "ItemCompletedNotification":
            self._emit_item_events(getattr(payload, "item", None), event_callback)

    async def execute(
        self,
        agent: AgentDef,
        context: dict[str, Any],
        rendered_prompt: str,
        tools: list[str] | None = None,
        interrupt_signal: asyncio.Event | None = None,
        event_callback: EventCallback | None = None,
    ) -> AgentOutput:
        """Execute one agent as a Codex turn.

        Raises:
            ProviderError: On a declared ``tools:`` allowlist, a failed turn,
                or a response that stays unparseable after the recovery
                budget is spent.
            ValidationError: On an unsupported reasoning effort, or a response
                that parses but does not match the declared schema after
                recovery.
        """
        self._reject_tool_allowlist(tools, agent)

        # Resolve everything that can fail on configuration alone *before*
        # starting the app-server: a rejected reasoning effort or an
        # over-deep schema is a workflow error, and paying for a process
        # spawn to report it just makes the failure slower.
        effort = self._resolve_effort(agent)
        model = getattr(agent, "model", None) or self._model
        output_schema = self._build_output_schema(agent.output) if agent.output else None

        client = await self._ensure_client()

        thread = await self._open_thread(client, agent, model)
        turn_input = self._build_turn_input(rendered_prompt)
        limit = (
            agent.max_session_seconds
            if agent.max_session_seconds is not None
            else self._max_session_seconds
        )
        deadline = asyncio.get_running_loop().time() + limit if limit is not None else None

        result = await self._run_turn(
            thread,
            turn_input,
            output_schema=output_schema,
            effort=effort,
            model=model,
            interrupt_signal=interrupt_signal,
            event_callback=event_callback,
            cwd=self._resolve_cwd(agent),
            max_session_seconds=limit,
            deadline=deadline,
        )

        await self._verify_backend(thread, model)
        self._record_thread_id(agent, thread)
        interrupted = result.interrupted

        if result.status.endswith("failed"):
            message = getattr(result.error, "message", None) or "Codex turn failed."
            raise ProviderError(f"Agent '{agent.name}': {message}")
        if not interrupted and not result.status.endswith("completed"):
            raise ProviderError(
                f"Agent '{agent.name}' Codex turn did not complete: {result.status}"
            )

        content = await self._resolve_content(
            result,
            thread,
            agent,
            output_schema=output_schema,
            effort=effort,
            model=model,
            event_callback=event_callback,
            partial=interrupted,
            deadline=deadline,
            max_session_seconds=limit,
        )

        # ``ThreadTokenUsage`` nests ``total`` / ``last`` breakdowns, so
        # reading flat token attributes off the wrapper yields ``None``.
        usage = result.usage
        total = getattr(usage, "total", None)
        return AgentOutput(
            content=content,
            raw_response=result.final_response,
            input_tokens=getattr(total, "input_tokens", None),
            output_tokens=getattr(total, "output_tokens", None),
            tokens_used=getattr(total, "total_tokens", None),
            cache_read_tokens=getattr(total, "cached_input_tokens", 0) or 0,
            cache_write_tokens=getattr(total, "cache_write_input_tokens", 0) or 0,
            model=model,
            partial=interrupted,
            session_id=_thread_id(thread),
        )

    async def _verify_backend(self, thread: Any, model: str | None) -> None:
        """Attest the app-server's actual thread before any paid turn."""
        if not self._routed:
            return
        expected = self._model_provider
        try:
            observed = (await thread.read()).thread
            provider = observed.model_provider
            observed_model = observed.model
        except Exception as exc:
            raise ProviderError(f"Cannot attest {self._label} session backend: {exc}") from exc
        if provider != expected or not model or observed_model != model:
            raise ProviderError(
                f"{self._label} backend mismatch: session provider={provider!r}, "
                f"model={observed_model!r}; expected {expected}, {model!r}. "
                "Refusing ChatGPT/native fallback."
            )

    async def _open_thread(self, client: Any, agent: AgentDef, model: str | None) -> Any:
        """Start/resume a thread, refusing any requested-backend mismatch."""
        kwargs: dict[str, Any] = {"approval_mode": self._approval_mode}
        if model is not None:
            kwargs["model"] = model
        if self._routed:
            kwargs["model_provider"] = self._model_provider
        if self._sandbox is not None:
            kwargs["sandbox"] = self._sandbox
        cwd = self._resolve_cwd(agent)
        if cwd is not None:
            kwargs["cwd"] = cwd
        if agent.system_prompt:
            kwargs["developer_instructions"] = agent.system_prompt
        existing = self._restored_thread_ids.pop(agent.name, None)
        if existing:
            try:
                thread = await client.thread_resume(existing, **kwargs)
            except Exception as exc:
                if self._routed:
                    raise ProviderError(
                        f"{self._label} session resume failed; no fallback: {exc}"
                    ) from exc
                logger.debug(
                    "Codex thread %s could not resume; starting fresh", existing, exc_info=True
                )
                thread = await client.thread_start(**kwargs)
        else:
            thread = await client.thread_start(**kwargs)
        await self._verify_backend(thread, model)
        return thread

    def _record_thread_id(self, agent: AgentDef, thread: Any) -> None:
        """Remember this thread id so a checkpoint can reattach to it."""
        thread_id = _thread_id(thread)
        if thread_id:
            self._thread_ids[agent.name] = thread_id

    async def _resolve_content(
        self,
        result: Any,
        thread: Any,
        agent: AgentDef,
        *,
        output_schema: dict[str, Any] | None,
        effort: str | None,
        model: str | None,
        event_callback: EventCallback | None,
        partial: bool,
        deadline: float | None,
        max_session_seconds: float | None,
    ) -> dict[str, Any]:
        """Parse and validate the final response, re-prompting on failure.

        Codex returns a string even when ``output_schema`` is set, and a
        schema violation is not reported as a typed error -- so parsing and
        validation happen here, and a failure is corrected in-session by
        running a further turn on the same thread. ``steer()`` is deliberately
        not used: it requires an *active* turn, and by this point the turn has
        completed.
        """
        raw = result.final_response or ""

        if not agent.output:
            return {"response": raw}

        attempt = 0
        current = raw
        last_error: Exception | None = None

        while attempt <= _MAX_PARSE_RECOVERY_ATTEMPTS:
            try:
                parsed = parse_json_output(current)
                normalized = normalize_agent_output(parsed, agent.output)
                validate_output(normalized, agent.output)
                return normalized
            except ValidationError as exc:
                last_error = exc
                is_schema_failure = not isinstance(
                    getattr(exc, "__cause__", None), json.JSONDecodeError
                )
            except Exception as exc:  # pragma: no cover - defensive
                last_error = exc
                is_schema_failure = False

            if partial:
                # An interrupted turn is best-effort by definition; surface
                # what arrived rather than burning the recovery budget.
                return {"response": current}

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
                current,
                output_schema or {},
                is_schema_failure=is_schema_failure,
            )
            retry = await self._run_turn(
                thread,
                recovery_prompt,
                output_schema=output_schema,
                effort=effort,
                model=model,
                interrupt_signal=None,
                event_callback=event_callback,
                cwd=self._resolve_cwd(agent),
                max_session_seconds=max_session_seconds,
                deadline=deadline,
            )
            if retry.interrupted or not retry.status.endswith("completed"):
                message = getattr(retry.error, "message", None) or retry.status
                raise ProviderError(
                    f"Agent '{agent.name}' parse recovery did not complete: {message}"
                )
            current = retry.final_response or ""

        # Budget spent. Re-raise the original ValidationError where we have
        # one -- it names the field and the expected type, which a generic
        # ProviderError would throw away.
        if isinstance(last_error, ValidationError):
            raise last_error
        raise ProviderError(
            f"Agent '{agent.name}' returned a response that could not be parsed "
            f"as JSON after {_MAX_PARSE_RECOVERY_ATTEMPTS} recovery attempts: "
            f"{last_error}",
            suggestion="Simplify the output schema, or check the model's instructions.",
        )
