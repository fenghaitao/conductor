"""Google Antigravity CLI provider — runs agents via the local ``agy`` CLI.

Delegates the agentic loop (file operations, shell execution, search, skills,
and conversation persistence) to the authenticated ``agy`` CLI using its
headless ``--output-format stream-json`` protocol. This uses the operator's
logged-in ``agy`` subscription out of the box—without requiring a separate
``GEMINI_API_KEY``—matching the subscription-first design of
:mod:`conductor.providers.claude_agent_sdk` and :mod:`conductor.providers.codex`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shlex
import shutil
import signal
import sys
import tempfile
from collections.abc import Mapping
from contextlib import suppress
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from conductor.exceptions import ProviderError, ValidationError
from conductor.executor.output import parse_json_output, validate_output
from conductor.providers._event_format import (
    emit_parse_recovery_event,
    extract_tool_result_text,
    format_tool_arguments,
)
from conductor.providers._output_shape import normalize_agent_output
from conductor.providers._recovery_prompt import build_parse_recovery_prompt
from conductor.providers._schema import (
    SchemaDepthError,
    build_json_schema_properties,
    build_prompt_schema_properties,
)
from conductor.providers.antigravity_backend import (
    AGENT_PROVIDERS_ROOT_ENV,
    NATIVE_DEFAULT_MODEL,
    backend_environment,
    backend_label,
    backend_settings,
    default_effort,
    default_model,
    ensure_cth_service_ready,
    resolve_backend,
    split_model_effort_suffix,
    supported_efforts,
    validate_saved_settings,
)
from conductor.providers.base import AgentOutput, AgentProvider, EventCallback
from conductor.providers.capabilities import ProviderCapabilities
from conductor.providers.reasoning import ReasoningEffort, resolve_reasoning_effort

if TYPE_CHECKING:
    from conductor.config.schema import AgentDef, OutputField

logger = logging.getLogger(__name__)

_DEFAULT_MODEL: Final[str] = NATIVE_DEFAULT_MODEL
_CLI_ENV_VAR: Final[str] = "ANTIGRAVITY_CLI_PATH"
_NOTOOLS_AGENT_NAME: Final[str] = "conductor-notools"
_MAX_SCHEMA_DEPTH: Final[int] = 10
_MAX_PARSE_RECOVERY_ATTEMPTS: Final[int] = 2
_MAX_ARG_PROMPT_BYTES: Final[int] = 65_536
_STREAM_LINE_LIMIT: Final[int] = 16 * 1024 * 1024
_STDERR_PREVIEW_LIMIT: Final[int] = 4_096

# Conductor's unified effort levels map 1:1 onto ``agy --effort``.
_EFFORT_MAP: Final[dict[str, str]] = {
    "low": "low",
    "medium": "medium",
    "high": "high",
    "xhigh": "xhigh",
}

# Opt-in guards for tool-enabled agents, both run-scoped. When either is set,
# every ``agy`` turn gets ``--add-dir`` on a temporary folder whose
# ``.agents/hooks.json`` registers a PreToolUse hook (the person's own ``agy``
# settings are not changed):
# - ``CONDUCTOR_ANTIGRAVITY_OFFLINE`` (truthy) denies agy's web, browser and
#   MCP tools and shell commands that reach the network;
# - ``CONDUCTOR_ANTIGRAVITY_DENY_PATHS`` (a JSON array of regular expressions)
#   denies any tool call whose path, directory, file, cwd, command, target,
#   search or URL arguments match one of them;
# - ``CONDUCTOR_ANTIGRAVITY_ALLOW_COMMANDS`` (a JSON array of regular
#   expressions) exempts a ``run_command`` line from the offline network check
#   when the whole line matches one of them and holds no shell operator,
#   redirection or substitution (deny paths still apply), for a workflow's own
#   vetted fetch command;
# - ``CONDUCTOR_ANTIGRAVITY_GUARD_LOG`` (a file path) makes the hook append one
#   JSON line per checked tool call: the tool, its path-like arguments in full,
#   the decision and the rule that decided (for audits; the event log may
#   shorten long arguments).
# File and shell tools otherwise stay on. Both settings are saved in the
# checkpoint state so a resumed run keeps them.
_OFFLINE_ENV_VAR: Final[str] = "CONDUCTOR_ANTIGRAVITY_OFFLINE"
_DENY_PATHS_ENV_VAR: Final[str] = "CONDUCTOR_ANTIGRAVITY_DENY_PATHS"
_ALLOW_COMMANDS_ENV_VAR: Final[str] = "CONDUCTOR_ANTIGRAVITY_ALLOW_COMMANDS"
_GUARD_LOG_ENV_VAR: Final[str] = "CONDUCTOR_ANTIGRAVITY_GUARD_LOG"
_GUARD_HOOK_NAME: Final[str] = "conductor-guard"
_GUARD_HOOK_SCRIPT: Final[str] = "conductor_guard_hook.py"
_GUARD_HOOK_CONFIG: Final[str] = "conductor_guard.json"
_OFFLINE_HOOK_MATCHER: Final[str] = (
    "search_web|read_url_content|search_marketplace|generate_image"
    "|call_mcp_tool|read_resource|list_resources"
    "|.*browser.*|run_command"
)
_GUARD_HOOK_SOURCE: Final[str] = r'''"""Conductor PreToolUse guard hook for agy (generated)."""
import json
import re
import sys
from pathlib import Path

CONFIG = json.loads((Path(__file__).resolve().parent / "conductor_guard.json").read_text())
DENY = [re.compile(pattern) for pattern in CONFIG.get("deny_paths", [])]
ALLOW = [re.compile(pattern) for pattern in CONFIG.get("allow_commands", [])]
SHELL_OPERATOR = re.compile(r"[;&|<>`\n\r]|\$[({]")
NETWORK_TOOLS = {
    "search_web", "read_url_content", "search_marketplace", "generate_image",
    "call_mcp_tool", "read_resource", "list_resources",
}
NETWORK_PROGRAMS = {
    "gh", "curl", "wget", "ssh", "scp", "sftp", "ftp", "telnet", "nc", "ncat", "rsync",
}
GIT_NETWORK = {"fetch", "pull", "clone", "ls-remote", "push", "remote"}
PREFIXES = {"sudo", "env", "time", "nohup", "exec", "xargs", "command", "timeout"}
SEGMENT_SPLIT = re.compile(r"[;&|\n`()]|\$\(")
URL = re.compile(r"\b(?:https?|ftp)://")
PATH_KEY = re.compile(r"path|file|dir|cwd|command|target|search|uri|url", re.I)
NETWORK_REASON = (
    "Network access is disabled for this workflow run: no web search, URL "
    "fetch, browser, MCP or network commands. Work only from local files."
)
DENY_REASON = (
    "This location is off limits for this workflow run (deny pattern {index}). "
    "Work only from the inputs the task lists."
)


def network_command(command):
    if URL.search(command):
        return True
    for segment in SEGMENT_SPLIT.split(command):
        words = segment.split()
        while words and (words[0] in PREFIXES or "=" in words[0] or words[0].isdigit()):
            words = words[1:]
        if not words:
            continue
        program = words[0].rsplit("/", 1)[-1].strip("'\"")
        if program in NETWORK_PROGRAMS:
            return True
        if program == "git":
            rest = words[1:]
            while rest and rest[0].startswith("-"):
                rest = rest[2:] if rest[0] in {"-C", "-c"} else rest[1:]
            if rest and rest[0] in GIT_NETWORK:
                return True
    return False


def allowed_command(command):
    if SHELL_OPERATOR.search(command):
        return False
    return any(pattern.fullmatch(command.strip()) for pattern in ALLOW)


def path_values(value, key=""):
    if isinstance(value, dict):
        for k, v in value.items():
            yield from path_values(v, str(k))
    elif isinstance(value, list):
        for v in value:
            yield from path_values(v, key)
    elif isinstance(value, str) and PATH_KEY.search(key):
        yield value


def decide(payload):
    """Return (decision, reason, kind); kind names the rule that decided."""
    call = payload.get("toolCall") or {}
    name = str(call.get("name") or "")
    args = call.get("args") or {}
    for value in path_values(args):
        for index, pattern in enumerate(DENY, 1):
            if pattern.search(value):
                return "deny", DENY_REASON.format(index=index), f"deny-path:{index}"
    if CONFIG.get("offline"):
        if name in NETWORK_TOOLS or "browser" in name:
            return "deny", NETWORK_REASON, "network"
        if name == "run_command":
            command = str(args.get("CommandLine") or args.get("command") or "")
            if allowed_command(command):
                return "allow", None, "allowed-command"
            if network_command(command):
                return "deny", NETWORK_REASON, "network"
    return "allow", None, ""


def log(payload, decision, kind):
    path = CONFIG.get("log")
    if not path:
        return
    call = payload.get("toolCall") or {}
    record = {
        "tool": str(call.get("name") or ""),
        "values": [value[:4000] for value in path_values(call.get("args") or {})][:20],
        "decision": decision,
        "kind": kind,
    }
    try:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")
    except OSError:
        pass


def main():
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        payload = {}
    decision, reason, kind = decide(payload)
    log(payload, decision, kind)
    out = {"decision": decision}
    if reason:
        out["reason"] = reason
    sys.stdout.write(json.dumps(out))


if __name__ == "__main__":
    main()
'''


def _offline_from_env() -> bool:
    """Return whether ``CONDUCTOR_ANTIGRAVITY_OFFLINE`` asks for offline agents."""
    raw = (os.environ.get(_OFFLINE_ENV_VAR) or "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _validate_deny_paths(value: Any, source: str) -> list[str]:
    """Return ``value`` as a list of compilable regular expressions or raise."""
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        raise ProviderError(f"{source} must be a JSON array of non-empty regular expressions.")
    for item in value:
        try:
            re.compile(item)
        except re.error as exc:
            raise ProviderError(
                f"{source} has an invalid regular expression {item!r}: {exc}"
            ) from exc
    return list(value)


def _patterns_from_env(name: str) -> list[str]:
    """Return the regular expressions in the JSON array environment variable ``name``."""
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except ValueError as exc:
        raise ProviderError(f"{name} is not valid JSON: {exc}") from exc
    return _validate_deny_paths(value, name)


def _guard_log_from_env() -> str | None:
    """Return the absolute ``CONDUCTOR_ANTIGRAVITY_GUARD_LOG`` path, if set."""
    raw = (os.environ.get(_GUARD_LOG_ENV_VAR) or "").strip()
    return str(Path(raw).expanduser().absolute()) if raw else None


def _deny_paths_from_env() -> list[str]:
    """Return the regular expressions in ``CONDUCTOR_ANTIGRAVITY_DENY_PATHS``."""
    return _patterns_from_env(_DENY_PATHS_ENV_VAR)


def _write_guard_hooks_dir(
    base_dir: Path,
    *,
    offline: bool,
    deny_paths: list[str],
    allow_commands: list[str] | None = None,
    log_path: str | None = None,
) -> None:
    """Write ``.agents/hooks.json``, the guard hook script and its config under ``base_dir``.

    ``agy`` runs hook commands from the folder that holds ``hooks.json``, so
    the script path is relative to ``.agents``. The script runs on the same
    Python interpreter as Conductor, in isolated mode. Deny patterns apply to
    every tool; the offline checks only need the network-capable tools.
    """
    agents_dir = base_dir / ".agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    (agents_dir / _GUARD_HOOK_SCRIPT).write_text(_GUARD_HOOK_SOURCE, encoding="utf-8")
    (agents_dir / _GUARD_HOOK_CONFIG).write_text(
        json.dumps(
            {
                "offline": offline,
                "deny_paths": deny_paths,
                "allow_commands": list(allow_commands or []),
                "log": log_path or "",
            }
        ),
        encoding="utf-8",
    )
    command = f"{shlex.quote(sys.executable)} -I ./{_GUARD_HOOK_SCRIPT}"
    hooks = {
        _GUARD_HOOK_NAME: {
            "PreToolUse": [
                {
                    "matcher": ".*" if deny_paths else _OFFLINE_HOOK_MATCHER,
                    "hooks": [{"type": "command", "command": command, "timeout": 10}],
                }
            ]
        }
    }
    (agents_dir / "hooks.json").write_text(json.dumps(hooks, indent=2), encoding="utf-8")


@dataclass(slots=True)
class _UsageSnapshot:
    """Normalized token counts extracted from ``agy`` stream-json usage payloads."""

    input_tokens: int | None = None
    output_tokens: int | None = None
    tokens_used: int | None = None
    cache_read_tokens: int | None = None

    def add(self, other: _UsageSnapshot) -> _UsageSnapshot:
        """Sum two usage snapshots across in-session parse-recovery turns."""

        def _sum_opt(a: int | None, b: int | None) -> int | None:
            if a is None and b is None:
                return None
            return (a or 0) + (b or 0)

        inp = _sum_opt(self.input_tokens, other.input_tokens)
        out = _sum_opt(self.output_tokens, other.output_tokens)
        tot = _sum_opt(self.tokens_used, other.tokens_used)
        if tot is None and inp is not None and out is not None:
            tot = inp + out
        cached = _sum_opt(self.cache_read_tokens, other.cache_read_tokens)
        return _UsageSnapshot(
            input_tokens=inp,
            output_tokens=out,
            tokens_used=tot,
            cache_read_tokens=cached,
        )


@dataclass(slots=True)
class _TurnOutcome:
    """Collected result of a single ``agy --output-format stream-json`` invocation."""

    final_text: str
    structured_output: Any
    interrupted: bool
    turn_count: int
    session_id: str | None
    resolved_model: str | None
    usage: _UsageSnapshot


def _int_or_none(value: Any) -> int | None:
    """Return ``value`` when it is a non-boolean integer, otherwise ``None``."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _parse_usage_dict(raw: Any) -> _UsageSnapshot | None:
    """Parse an ``agy`` JSON usage dict into :class:`_UsageSnapshot`."""
    if not isinstance(raw, Mapping):
        return None
    inp = _int_or_none(raw.get("input_tokens"))
    if inp is None:
        inp = _int_or_none(raw.get("prompt_tokens"))
    out = _int_or_none(raw.get("output_tokens"))
    if out is None:
        out = _int_or_none(raw.get("completion_tokens"))
    tot = _int_or_none(raw.get("total_tokens"))
    if tot is None and inp is not None and out is not None:
        tot = inp + out
    cached = _int_or_none(raw.get("cache_read_tokens"))
    if cached is None:
        cached = _int_or_none(raw.get("cache_read_input_tokens"))
    if inp is None and out is None and tot is None and cached is None:
        return None
    return _UsageSnapshot(
        input_tokens=inp,
        output_tokens=out,
        tokens_used=tot,
        cache_read_tokens=cached,
    )


def find_agy_cli(explicit_path: str | Path | None = None) -> str | None:
    """Locate the ``agy`` CLI executable.

    Resolution order:
    1. Explicit ``cli_path`` passed to :class:`AntigravityProvider`.
    2. ``$ANTIGRAVITY_CLI_PATH`` environment variable (if set, must exist; does
       not silently fall back to another binary on a typo).
    3. ``shutil.which("agy")`` on ``PATH``.
    4. Standard per-user and system install locations created by ``agy install``.

    Args:
        explicit_path: Optional explicit path configured on the provider.

    Returns:
        Resolved path to the ``agy`` executable, or ``None`` if not found.
    """
    if explicit_path is not None:
        candidate = Path(explicit_path).expanduser().absolute()
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
        logger.warning(
            "Configured agy cli_path=%r is missing or not executable.", str(explicit_path)
        )
        return None

    env_override = os.environ.get(_CLI_ENV_VAR)
    if env_override is not None and env_override.strip():
        candidate = Path(env_override.strip()).expanduser().absolute()
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
        logger.warning(
            "%s=%r does not point to an executable file.",
            _CLI_ENV_VAR,
            env_override,
        )
        return None

    which_hit = shutil.which("agy")
    if which_hit:
        return str(Path(which_hit).absolute())

    home = Path.home()
    for fallback in (
        home / ".local" / "bin" / "agy",
        home / ".antigravity" / "bin" / "agy",
        Path("/usr/local/bin/agy"),
        Path("/opt/homebrew/bin/agy"),
        Path("/usr/bin/agy"),
    ):
        if fallback.is_file() and os.access(fallback, os.X_OK):
            return str(fallback.absolute())

    return None


def _write_notools_agent_dir(
    base_dir: Path,
    system_prompt: str | None,
    *,
    allow_finish: bool = False,
) -> None:
    """Write a temporary ``conductor-notools`` Markdown agent definition.

    Passing ``--add-dir <base_dir> --agent conductor-notools`` disables all
    workspace/shell/browser built-in tools and ambient MCP/plugin customizations
    for agents that explicitly set ``tools: []``. When ``allow_finish`` is
    ``True`` (because ``--json-schema`` is active), ``finish`` is retained so
    ``agy`` can record the schema-validated ``structured_output`` payload on the
    first turn without reminder retries.
    """
    agents_dir = base_dir / ".agents" / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    instructions = (
        system_prompt.strip()
        if system_prompt and system_prompt.strip()
        else "Follow the user's instructions carefully and accurately."
    )
    tools_yaml = "[finish]" if allow_finish else "[]"
    content = (
        "---\n"
        f"name: {_NOTOOLS_AGENT_NAME}\n"
        "description: Conductor toolless workflow agent\n"
        "mainAgent: true\n"
        f"tools: {tools_yaml}\n"
        "inheritCustomizations: false\n"
        "---\n"
        "# System Prompt\n\n"
        f"{instructions}\n"
    )
    (agents_dir / f"{_NOTOOLS_AGENT_NAME}.md").write_text(content, encoding="utf-8")


def _classify_cli_error_suggestion(detail: str, *, backend: str = "native") -> str:
    """Return an actionable operator hint for a failed ``agy`` invocation."""
    lower = detail.lower()
    if backend == "cth":
        if any(
            k in lower
            for k in (
                "not signed in",
                "sign in",
                "authentication",
                "unauthenticated",
                "api key",
                "unauthorized",
                "connection refused",
                "401",
                "403",
            )
        ):
            return (
                "Verify that the CTH gateway is running (`cth/service/cth_service.sh --status`) "
                "and that CTH_SERVICE_KEY / CTH_SERVICE_KEY_FILE matches the running service."
            )
        if "unknown model" in lower or "available models" in lower or "--model" in lower:
            return (
                "CTH Gemini defaults to `gemini-4-argon` and `gemini-3.8-flash` "
                "(override with CTH_AGY_MODELS). Check `default_model` / `model`."
            )
        if "effort" in lower or "thinking" in lower:
            return (
                "CTH Gemini supports `low`, `medium`, and `high` effort (not `xhigh`), "
                "and suffixed model IDs cannot be combined with a conflicting `--effort`."
            )
        return (
            "Verify that the CTH service is healthy (`cth/service/cth_service.sh --status`) "
            "and check ~/.local/state/agent-providers/cth/ logs."
        )

    if any(
        k in lower
        for k in ("not signed in", "sign in", "authentication", "unauthenticated", "api key")
    ):
        return (
            "Run `agy` interactively in your terminal once to sign in with your "
            "Antigravity subscription, then retry."
        )
    if "unknown model" in lower or "available models" in lower or "--model" in lower:
        return (
            "Run `agy models` to list model IDs available to your Antigravity "
            "subscription and update `default_model` / `model`."
        )
    if "effort" in lower or "thinking" in lower:
        return (
            "Not every model offers every effort variant (for example, "
            "`gemini-3.8-flash` supports low/medium/high while `gemini-4-hydrogen` "
            "and `gemini-4-neon` also support xhigh). Check `agy models`."
        )
    return "Verify that `agy` is signed in (`agy models`) and check network connectivity."


def _is_retryable_message(message: str) -> bool:
    """Classify transient network, rate-limit, and 5xx errors as retryable."""
    lower = message.lower()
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
        "timed out",
    )
    return any(marker in lower for marker in retryable_markers)


class AntigravityProvider(AgentProvider):
    """Google Antigravity CLI provider.

    Spawns the local ``agy`` CLI in headless ``--output-format stream-json``
    mode so workflows run against the user's logged-in ``agy`` subscription
    (or any auth method configured in ``agy``) with streaming tool events,
    structured JSON schema output, reasoning effort, and conversation resume.
    """

    CAPABILITIES = ProviderCapabilities(
        tier="experimental",
        # Like ``claude-agent-sdk`` and ``codex``, MCP servers are managed by
        # ``agy``'s own config (`agy mcp` / `~/.gemini/config/mcp_config.json`)
        # rather than per-session CLI flags; ``runtime.mcp_servers`` is refused.
        mcp_tools=False,
        # Per-agent ``tools: []`` disables all tools via an isolated custom
        # agent definition. Non-empty ``tools: [<names>]`` allowlists are
        # refused because workflow tool names do not map to ``agy`` tool IDs.
        workflow_tools_passthrough=False,
        # ``agy --output-format stream-json`` emits NDJSON ``init``,
        # ``step_update``, and ``result`` lines incrementally over stdout.
        streaming_events=True,
        # ``agy`` stream-json reports ``thinking_tokens`` in ``usage``; raw
        # thought text is forwarded when present on ``step_update``, but is not
        # emitted across all subscription models, so declare ``False`` honestly.
        agent_reasoning_events=False,
        # Forwarded directly via ``agy --effort <level>``.
        reasoning_effort=("low", "medium", "high", "xhigh"),
        # Enforced via ``agy --json-schema`` plus prompt schema injection and
        # parse recovery (in-session for tool-enabled agents).
        structured_output="prompt_injection",
        # ``interrupt_signal`` terminates the active ``agy`` subprocess and
        # returns accumulated partial output.
        interrupt=True,
        # Enforced via monotonic wall-clock deadline across subprocess startup,
        # NDJSON streaming, and parse-recovery turns.
        max_session_seconds=True,
        # ``conversation_id`` is captured from the initial ``init`` event and
        # reattached via ``agy --conversation <id>`` on ``conductor resume``
        # for tool-enabled agents only; toolless steps restart without a session ID.
        # Public backend routing (``native`` vs ``cth``) is checkpointed under
        # ``provider_state.antigravity`` so resumed sessions stay on the same gateway.
        checkpoint_resume=True,
        # Token counts (input, output, cache_read, total) come from ``result.usage``.
        usage_tracking=True,
        # Each ``execute()`` spawns an isolated ``agy`` subprocess and conversation.
        concurrent_safe=True,
        upstream_pin="agy-cli",
        maintainer="unassigned (experimental)",
    )

    def __init__(
        self,
        model: str | None = None,
        mcp_servers: dict[str, Any] | None = None,
        max_session_seconds: float | None = None,
        default_reasoning_effort: ReasoningEffort | None = None,
        cli_path: str | Path | None = None,
        backend: str | None = None,
        checkpoint_state: dict[str, Any] | None = None,
        **_ignored: Any,
    ) -> None:
        """Initialize the Antigravity CLI provider.

        Args:
            model: Default ``agy`` model identifier when an agent omits ``model:``.
            mcp_servers: Workflow MCP server map (must be empty/``None``;
                non-empty maps are rejected because ``agy`` manages MCP servers
                through ``agy mcp``).
            max_session_seconds: Default wall-clock session timeout in seconds.
            default_reasoning_effort: Workflow-wide default reasoning effort.
            cli_path: Optional explicit path to the ``agy`` binary.
            backend: Explicit ``native`` or ``cth`` backend. When omitted, uses
                ``CONDUCTOR_ANTIGRAVITY_BACKEND`` (default ``native``).
            checkpoint_state: Saved public backend settings restored before
                connection validation or execution on checkpoint resume.
            **_ignored: Unused runtime kwargs accepted for factory uniformity.

        Raises:
            ProviderError: If non-empty ``mcp_servers`` are supplied, the
                requested backend is unknown, or checkpoint settings conflict.
        """
        if mcp_servers:
            raise ProviderError(
                "antigravity does not support workflow MCP servers "
                f"(received {sorted(mcp_servers)!r}).",
                suggestion=(
                    "Configure MCP servers via `agy mcp` (~/.gemini/config/mcp_config.json), "
                    "remove `runtime.mcp_servers`, or use the `copilot` or `claude` provider."
                ),
            )

        if checkpoint_state is not None:
            saved_settings = checkpoint_state.get("backend_settings")
            if saved_settings is None:
                raise ProviderError("Antigravity checkpoint is missing public backend settings")
            validated = validate_saved_settings(saved_settings)
            self._backend = validated["backend"]
            if backend is not None and resolve_backend(backend) != self._backend:
                raise ProviderError("Requested Antigravity backend conflicts with the checkpoint")
            self._backend_settings: dict[str, Any] = deepcopy(validated)
            self._offline = bool(checkpoint_state.get("offline")) or _offline_from_env()
            saved_deny = _validate_deny_paths(
                checkpoint_state.get("deny_paths", []), "Antigravity checkpoint deny_paths"
            )
            self._deny_paths = list(dict.fromkeys([*saved_deny, *_deny_paths_from_env()]))
            saved_allow = _validate_deny_paths(
                checkpoint_state.get("allow_commands", []),
                "Antigravity checkpoint allow_commands",
            )
            self._allow_commands = list(
                dict.fromkeys([*saved_allow, *_patterns_from_env(_ALLOW_COMMANDS_ENV_VAR)])
            )
            saved_log = checkpoint_state.get("guard_log")
            if saved_log is not None and not isinstance(saved_log, str):
                raise ProviderError("Invalid Antigravity checkpoint guard_log")
            self._guard_log = _guard_log_from_env() or saved_log or None
        else:
            self._backend = resolve_backend(backend)
            self._backend_settings = backend_settings(self._backend)
            self._offline = _offline_from_env()
            self._deny_paths = _deny_paths_from_env()
            self._allow_commands = _patterns_from_env(_ALLOW_COMMANDS_ENV_VAR)
            self._guard_log = _guard_log_from_env()

        self._label = backend_label(self._backend)
        self._default_model = model or default_model(self._backend)
        self._max_session_seconds = max_session_seconds
        self._default_reasoning_effort = default_reasoning_effort
        self._cli_path = Path(cli_path) if cli_path is not None else None

        self._backend_lock = asyncio.Lock()
        self._cth_ready = False
        self._session_ids: dict[str, str] = {}
        self._resume_session_ids: dict[str, str] = {}

    def get_checkpoint_state(self) -> dict[str, dict[str, Any]]:
        """Persist public backend routing settings without any credentials."""
        state: dict[str, Any] = {"backend_settings": deepcopy(self._backend_settings)}
        if self._offline:
            state["offline"] = True
        if self._deny_paths:
            state["deny_paths"] = list(self._deny_paths)
        if self._allow_commands:
            state["allow_commands"] = list(self._allow_commands)
        if self._guard_log:
            state["guard_log"] = self._guard_log
        return {"antigravity": state}

    def get_session_ids(self) -> dict[str, str]:
        """Return checkpointable ``agy`` conversation IDs keyed by agent name."""
        return self._session_ids.copy()

    def set_resume_session_ids(self, ids: dict[str, str]) -> None:
        """Store checkpoint conversation IDs to resume via ``--conversation``."""
        self._resume_session_ids = dict(ids or {})

    async def close(self) -> None:
        """Clean up provider resources (each execution manages its own subprocess)."""

    async def _ensure_cth_ready(self) -> None:
        """Ensure the CTH gateway is running and reachable once per provider."""
        if self._backend != "cth":
            return
        async with self._backend_lock:
            if self._cth_ready:
                return
            updated = await asyncio.to_thread(ensure_cth_service_ready, self._backend_settings)
            self._backend_settings = updated
            self._cth_ready = True

    async def _prepare_subprocess_env(self) -> dict[str, str] | None:
        """Return the child subprocess environment for the active backend.

        Returns ``None`` on ``native`` (inheriting the parent environment) and a
        gateway-configured copy with ``AGY_LLM_GATEWAY_*`` on ``cth``.
        """
        if self._backend == "native":
            return None

        try:
            return backend_environment(self._backend_settings)
        except ProviderError:
            if not self._cth_ready and (os.environ.get(AGENT_PROVIDERS_ROOT_ENV) or "").strip():
                await self._ensure_cth_ready()
                return backend_environment(self._backend_settings)
            raise

    async def validate_connection(self) -> bool:
        """Verify that ``agy`` is locatable and (for ``cth``) the gateway is ready.

        On ``native``, mirrors ``claude-agent-sdk`` with a fast offline binary
        lookup rather than spending subscription quota at creation time. On
        ``cth``, also confirms the local CTH gateway is healthy (auto-starting
        it via ``AGENT_PROVIDERS_ROOT`` if configured).

        Returns:
            ``True`` when the ``agy`` binary is found (and gateway ready for
            ``cth``), ``False`` if the ``agy`` binary is missing.

        Raises:
            ProviderError: On ``cth`` if the gateway cannot be reached or its
                key cannot be read.
        """
        resolved = find_agy_cli(self._cli_path)
        if resolved is None:
            logger.warning(
                "Antigravity CLI ('agy') not found on PATH, in ~/.local/bin/agy, or via %s. "
                "Install `agy` and sign in with your subscription before running workflows.",
                _CLI_ENV_VAR,
            )
            return False

        if self._backend == "cth":
            await self._ensure_cth_ready()

        return True

    def _require_cli_path(self) -> str:
        """Return the resolved ``agy`` path or raise :class:`ProviderError`."""
        resolved = find_agy_cli(self._cli_path)
        if resolved is not None:
            return resolved
        raise ProviderError(
            "Antigravity CLI ('agy') not found.",
            suggestion=(
                "Ensure `agy` is installed and on PATH (or set ANTIGRAVITY_CLI_PATH), "
                "and run `agy` once to sign in with your subscription."
            ),
        )

    def _resolve_effort(self, agent: AgentDef, model_name: str) -> str | None:
        """Resolve and validate ``reasoning.effort`` for ``agent`` and ``model_name``.

        Handles effort-suffixed model IDs (e.g. ``gemini-4-argon-high``):
        ``agy`` rejects ``--effort`` when the model ID already includes an
        effort suffix, so this returns ``None`` for suffixed models while still
        validating backend support and rejecting explicit agent-level conflicts.
        """
        allowed = supported_efforts(self._backend)
        _, model_suffix = split_model_effort_suffix(model_name)

        if model_suffix is not None:
            if model_suffix not in allowed:
                raise ValidationError(
                    f"Agent '{agent.name}' model '{model_name}' requests reasoning effort "
                    f"{model_suffix!r}, which the {self._label} backend does not support.",
                    suggestion=f"Use one of: {', '.join(allowed)}.",
                )
            if agent.reasoning is not None and agent.reasoning.effort is not None:
                explicit = str(agent.reasoning.effort)
                if explicit not in _EFFORT_MAP:
                    raise ValidationError(
                        f"Agent '{agent.name}' requests reasoning effort {explicit!r}, "
                        "which the antigravity provider does not recognise.",
                        suggestion=f"Use one of: {', '.join(allowed)}.",
                    )
                if explicit not in allowed:
                    raise ValidationError(
                        f"Agent '{agent.name}' requests reasoning effort {explicit!r}, "
                        f"which the {self._label} backend does not support.",
                        suggestion=f"Use one of: {', '.join(allowed)}.",
                    )
                if explicit != model_suffix:
                    raise ValidationError(
                        f"Agent '{agent.name}' model '{model_name}' conflicts with "
                        f"reasoning.effort={explicit!r}.",
                        suggestion=(
                            "Remove the effort suffix from `model` or align "
                            "`reasoning.effort` with the model suffix."
                        ),
                    )
            return None

        effort = resolve_reasoning_effort(agent, self._default_reasoning_effort)
        if effort is None:
            return default_effort(self._backend)

        effort_str = str(effort)
        mapped = _EFFORT_MAP.get(effort_str)
        if mapped is None:
            raise ValidationError(
                f"Agent '{agent.name}' requests reasoning effort {effort!r}, "
                "which the antigravity provider does not recognise.",
                suggestion=f"Use one of: {', '.join(allowed)}.",
            )
        if effort_str not in allowed:
            raise ValidationError(
                f"Agent '{agent.name}' requests reasoning effort {effort_str!r}, "
                f"which the {self._label} backend does not support.",
                suggestion=f"Use one of: {', '.join(allowed)}.",
            )
        return mapped

    @staticmethod
    def _resolve_disable_tools(tools: list[str] | None, agent: AgentDef) -> bool:
        """Return ``True`` when all tools should be disabled, or raise on non-empty allowlist.

        * ``agent.tools is None`` and ``tools is None``: full ``agy`` toolset
          with ``--dangerously-skip-permissions`` for unattended execution.
        * ``agent.tools == []`` or ``tools == []``: disable all tools via an
          isolated ``conductor-notools`` custom agent definition.
        * Non-empty allowlist: raise :class:`ProviderError` loudly.
        """
        raw_agent_tools = agent.tools
        if raw_agent_tools is not None:
            if len(raw_agent_tools) > 0:
                raise ProviderError(
                    f"Agent '{agent.name}' declares tools={raw_agent_tools!r}, but "
                    "antigravity does not support per-agent workflow tool allowlists "
                    "(workflow tool names do not translate to Antigravity CLI tool IDs).",
                    suggestion=(
                        "Remove the 'tools:' field to grant default Antigravity CLI "
                        "tools, or set 'tools: []' to disable all tools."
                    ),
                )
            return True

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
            return True

        return False

    @staticmethod
    def _build_json_schema(output: dict[str, OutputField]) -> dict[str, Any]:
        """Build the root ``object`` JSON Schema passed to ``agy --json-schema``."""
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
        }

    @staticmethod
    def _build_prompt_schema(output: dict[str, OutputField]) -> dict[str, Any]:
        """Build the human-readable prompt schema used for prompt injection & recovery."""
        try:
            return build_prompt_schema_properties(output, depth=0, max_depth=_MAX_SCHEMA_DEPTH)
        except SchemaDepthError as exc:
            raise ProviderError(
                f"Output schema nesting exceeds {_MAX_SCHEMA_DEPTH} levels"
            ) from exc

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
            logger.debug("Antigravity event subscriber failed for %s", event_type, exc_info=True)

    @staticmethod
    async def _terminate_process(proc: asyncio.subprocess.Process) -> None:
        """Gracefully interrupt then terminate/kill an in-flight ``agy`` subprocess."""
        if proc.returncode is not None:
            return
        with suppress(ProcessLookupError, OSError):
            proc.send_signal(signal.SIGINT)
        try:
            await asyncio.wait_for(proc.wait(), timeout=1.5)
            return
        except TimeoutError:
            pass

        with suppress(ProcessLookupError, OSError):
            proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=1.5)
            return
        except TimeoutError:
            pass

        with suppress(ProcessLookupError, OSError):
            proc.kill()
        with suppress(Exception):
            await asyncio.wait_for(proc.wait(), timeout=1.0)

    @staticmethod
    async def _drain_stderr(reader: asyncio.StreamReader) -> bytes:
        """Drain stderr concurrently, retaining only a bounded diagnostic tail."""
        tail = bytearray()
        while chunk := await reader.read(4096):
            tail.extend(chunk)
            if len(tail) > _STDERR_PREVIEW_LIMIT:
                del tail[:-_STDERR_PREVIEW_LIMIT]
        return bytes(tail)

    @staticmethod
    async def _finish_process(
        proc: asyncio.subprocess.Process,
        stderr_task: asyncio.Task[bytes] | None,
    ) -> bytes:
        await proc.wait()
        return await stderr_task if stderr_task is not None else b""

    async def _await_with_guards(
        self,
        coro: Any,
        *,
        agent_name: str,
        max_session_seconds: float | None,
        deadline: float | None,
        turn_count: int,
        interrupt_signal: asyncio.Event | None,
    ) -> tuple[Any, bool]:
        """Race ``coro`` against ``interrupt_signal`` and monotonic ``deadline``."""
        loop = asyncio.get_running_loop()
        timeout: float | None = None
        if deadline is not None:
            remaining = deadline - loop.time()
            if remaining <= 0:
                coro.close()
                raise ProviderError(
                    f"Agent '{agent_name}' exceeded maximum session duration of "
                    f"{max_session_seconds:.0f}s after {turn_count} turn(s)",
                    is_retryable=False,
                )
            timeout = remaining

        if interrupt_signal is None:
            try:
                if timeout is not None:
                    return await asyncio.wait_for(coro, timeout=timeout), False
                return await coro, False
            except TimeoutError as exc:
                raise ProviderError(
                    f"Agent '{agent_name}' exceeded maximum session duration of "
                    f"{max_session_seconds:.0f}s after {turn_count} turn(s)",
                    is_retryable=False,
                ) from exc

        if interrupt_signal.is_set():
            coro.close()
            return None, True

        main_task = asyncio.ensure_future(coro)
        interrupt_task = asyncio.create_task(interrupt_signal.wait())
        try:
            done, _ = await asyncio.wait(
                {main_task, interrupt_task},
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not done:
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
            if not main_task.done():
                main_task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await main_task
            if not interrupt_task.done():
                interrupt_task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await interrupt_task

    def _build_cli_args(
        self,
        cli_path: str,
        prompt: str,
        *,
        model_name: str,
        effort: str | None,
        json_schema: dict[str, Any] | None,
        conversation_id: str | None,
        disable_tools: bool,
        notools_dir: Path | None,
        use_stdin_stream: bool,
        guard_dir: Path | None = None,
    ) -> list[str]:
        """Construct the ``agy`` command-line invocation for a single turn."""
        args: list[str] = [
            cli_path,
            "--output-format",
            "stream-json",
            "--disable-slash-commands",
            f"--model={model_name}",
        ]
        if effort is not None:
            args.append(f"--effort={effort}")
        if json_schema is not None:
            args.append(f"--json-schema={json.dumps(json_schema, separators=(',', ':'))}")
        if conversation_id is not None:
            args.append(f"--conversation={conversation_id}")
        elif disable_tools and notools_dir is not None:
            args.extend(
                [
                    f"--add-dir={notools_dir}",
                    f"--agent={_NOTOOLS_AGENT_NAME}",
                ]
            )

        if not disable_tools:
            if guard_dir is not None:
                args.append(f"--add-dir={guard_dir}")
            args.append("--dangerously-skip-permissions")

        if use_stdin_stream:
            args.extend(["--input-format", "stream-json"])
        else:
            # Attach the prompt with ``=`` so prompts starting with ``-`` are
            # never misinterpreted as CLI flags by Go's flag parser.
            args.append(f"--print={prompt}")
        return args

    async def _run_cli_turn(
        self,
        cli_path: str,
        prompt: str,
        *,
        agent: AgentDef,
        model_name: str,
        effort: str | None,
        json_schema: dict[str, Any] | None,
        conversation_id: str | None,
        disable_tools: bool,
        max_session_seconds: float | None,
        deadline: float | None,
        interrupt_signal: asyncio.Event | None,
        event_callback: EventCallback | None,
        subprocess_env: dict[str, str] | None = None,
        starting_turn_count: int = 0,
    ) -> _TurnOutcome:
        """Spawn ``agy`` for one turn and stream its NDJSON events."""
        session_id: str | None = conversation_id
        resolved_model: str | None = model_name
        self._safe_emit(
            event_callback,
            "agent_turn_start",
            {"turn": "awaiting_model", "session_id": session_id},
        )

        prompt_bytes = prompt.encode("utf-8")
        use_stdin_stream = len(prompt_bytes) > _MAX_ARG_PROMPT_BYTES

        temp_ctx = (
            tempfile.TemporaryDirectory(prefix="conductor-agy-agent-")
            if (disable_tools and conversation_id is None)
            else None
        )
        guard_ctx = (
            tempfile.TemporaryDirectory(prefix="conductor-agy-guard-")
            if ((self._offline or self._deny_paths) and not disable_tools)
            else None
        )
        try:
            notools_dir: Path | None = None
            if temp_ctx is not None:
                notools_dir = Path(temp_ctx.name)
                _write_notools_agent_dir(
                    notools_dir,
                    agent.system_prompt,
                    allow_finish=json_schema is not None,
                )
            guard_dir: Path | None = None
            if guard_ctx is not None:
                guard_dir = Path(guard_ctx.name)
                _write_guard_hooks_dir(
                    guard_dir,
                    offline=self._offline,
                    deny_paths=self._deny_paths,
                    allow_commands=self._allow_commands,
                    log_path=self._guard_log,
                )

            cmd = self._build_cli_args(
                cli_path,
                prompt,
                model_name=model_name,
                effort=effort,
                json_schema=json_schema,
                conversation_id=conversation_id,
                disable_tools=disable_tools,
                notools_dir=notools_dir,
                use_stdin_stream=use_stdin_stream,
                guard_dir=guard_dir,
            )

            proc, spawn_interrupted = await self._await_with_guards(
                asyncio.create_subprocess_exec(
                    *cmd,
                    stdin=(
                        asyncio.subprocess.PIPE if use_stdin_stream else asyncio.subprocess.DEVNULL
                    ),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    cwd=agent.working_dir or None,
                    env=subprocess_env,
                    limit=_STREAM_LINE_LIMIT,
                ),
                agent_name=agent.name,
                max_session_seconds=max_session_seconds,
                deadline=deadline,
                turn_count=starting_turn_count,
                interrupt_signal=interrupt_signal,
            )
            if spawn_interrupted or proc is None:
                return _TurnOutcome(
                    final_text="",
                    structured_output=None,
                    interrupted=True,
                    turn_count=starting_turn_count,
                    session_id=session_id,
                    resolved_model=resolved_model,
                    usage=_UsageSnapshot(),
                )

            stderr_task = (
                asyncio.create_task(self._drain_stderr(proc.stderr))
                if proc.stderr is not None
                else None
            )
            try:
                interrupted = False
                if use_stdin_stream and proc.stdin is not None:
                    ndjson_msg = (
                        json.dumps(
                            {
                                "type": "user",
                                "message": {"role": "user", "content": prompt},
                            },
                            ensure_ascii=False,
                        ).encode("utf-8")
                        + b"\n"
                    )
                    try:
                        proc.stdin.write(ndjson_msg)
                        _, interrupted = await self._await_with_guards(
                            proc.stdin.drain(),
                            agent_name=agent.name,
                            max_session_seconds=max_session_seconds,
                            deadline=deadline,
                            turn_count=starting_turn_count,
                            interrupt_signal=interrupt_signal,
                        )
                    except (BrokenPipeError, ConnectionResetError):
                        # The CLI may have exited before reading the prompt.
                        # Collect its terminal events and stderr below.
                        pass
                    finally:
                        proc.stdin.close()
                    if interrupted:
                        await self._terminate_process(proc)

                turn_count = starting_turn_count
                in_model_turn = False
                all_text_parts: list[str] = []
                step_text_parts: list[str] = []
                non_json_lines: list[str] = []
                started_tool_steps: dict[int | str, int] = {}
                response_delta_steps: set[int] = set()
                running_usage = _UsageSnapshot()
                result_usage: _UsageSnapshot | None = None
                structured_output: Any = None
                result_response: str | None = None
                seen_result = False

                assert proc.stdout is not None
                while not interrupted:
                    try:
                        raw_line, line_interrupted = await self._await_with_guards(
                            proc.stdout.readline(),
                            agent_name=agent.name,
                            max_session_seconds=max_session_seconds,
                            deadline=deadline,
                            turn_count=turn_count,
                            interrupt_signal=interrupt_signal,
                        )
                    except ProviderError:
                        await self._terminate_process(proc)
                        raise

                    if line_interrupted:
                        await self._terminate_process(proc)
                        interrupted = True
                        break

                    if not raw_line:
                        break

                    line_str = raw_line.decode("utf-8", errors="replace").strip()
                    if not line_str:
                        continue

                    try:
                        payload = json.loads(line_str)
                    except json.JSONDecodeError:
                        logger.debug("Non-JSON stdout line from agy: %r", line_str[:200])
                        if len(non_json_lines) < 30:
                            non_json_lines.append(line_str)
                        else:
                            non_json_lines.pop(0)
                            non_json_lines.append(line_str)
                        continue

                    if not isinstance(payload, Mapping):
                        continue

                    event_kind = payload.get("event")
                    top_conv_id = payload.get("conversation_id")
                    if isinstance(top_conv_id, str) and top_conv_id:
                        session_id = top_conv_id
                        if not disable_tools:
                            self._session_ids[agent.name] = session_id

                    if event_kind == "init":
                        init_obj = payload.get("init")
                        if isinstance(init_obj, Mapping):
                            init_model = init_obj.get("model")
                            if isinstance(init_model, str) and init_model:
                                resolved_model = init_model

                    elif event_kind == "step_update":
                        step = payload.get("step_update")
                        if not isinstance(step, Mapping):
                            continue
                        step_conv_id = step.get("conversation_id")
                        if isinstance(step_conv_id, str) and step_conv_id:
                            session_id = step_conv_id
                            if not disable_tools:
                                self._session_ids[agent.name] = session_id

                        step_type = step.get("step_type")
                        state = step.get("state")
                        step_idx_raw = step.get("step_index")
                        step_idx = step_idx_raw if isinstance(step_idx_raw, int) else -1

                        step_usage = _parse_usage_dict(step.get("usage"))
                        if step_usage is not None and state == "DONE":
                            running_usage = running_usage.add(step_usage)

                        thinking = step.get("thinking_delta") or step.get("thinking")
                        if isinstance(thinking, str) and thinking:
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
                                {"content": thinking},
                            )

                        if step_type == "agent_response":
                            delta = step.get("text_delta")
                            if isinstance(delta, str) and delta:
                                response_delta_steps.add(step_idx)
                            elif step_idx not in response_delta_steps:
                                delta = step.get("text") or ""
                            if isinstance(delta, str) and delta:
                                if not in_model_turn:
                                    turn_count += 1
                                    in_model_turn = True
                                    self._safe_emit(
                                        event_callback,
                                        "agent_turn_start",
                                        {"turn": turn_count, "session_id": session_id},
                                    )
                                all_text_parts.append(delta)
                                step_text_parts.append(delta)
                                self._safe_emit(
                                    event_callback,
                                    "agent_message",
                                    {"content": delta},
                                )
                            elif state == "DONE" and not in_model_turn and step_usage is not None:
                                # Tool-planning response step with thinking/tool call and no prose.
                                turn_count += 1
                                in_model_turn = True
                                self._safe_emit(
                                    event_callback,
                                    "agent_turn_start",
                                    {"turn": turn_count, "session_id": session_id},
                                )

                        elif step_type == "tool" or isinstance(step.get("tool_info"), Mapping):
                            tool_info = step.get("tool_info")
                            info_map = tool_info if isinstance(tool_info, Mapping) else {}
                            tool_name = str(
                                step.get("tool_name") or info_map.get("name") or "unknown"
                            )
                            params = info_map.get("parameters")

                            tool_key = step_idx if step_idx >= 0 else tool_name
                            if state == "ACTIVE":
                                if not in_model_turn:
                                    turn_count += 1
                                    in_model_turn = True
                                    self._safe_emit(
                                        event_callback,
                                        "agent_turn_start",
                                        {"turn": turn_count, "session_id": session_id},
                                    )
                                if step_idx >= 0 and tool_key in started_tool_steps:
                                    continue
                                started_tool_steps[tool_key] = (
                                    started_tool_steps.get(tool_key, 0) + 1
                                )
                                self._safe_emit(
                                    event_callback,
                                    "agent_tool_start",
                                    {
                                        "tool_name": tool_name,
                                        "arguments": format_tool_arguments(params),
                                    },
                                )
                            elif state in ("DONE", "ERROR"):
                                if tool_key not in started_tool_steps:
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
                                        "agent_tool_start",
                                        {
                                            "tool_name": tool_name,
                                            "arguments": format_tool_arguments(params),
                                        },
                                    )
                                else:
                                    remaining = started_tool_steps[tool_key] - 1
                                    if remaining:
                                        started_tool_steps[tool_key] = remaining
                                    else:
                                        del started_tool_steps[tool_key]

                                raw_result = (
                                    step.get("error_message")
                                    or info_map.get("error")
                                    or info_map.get("output")
                                )
                                self._safe_emit(
                                    event_callback,
                                    "agent_tool_complete",
                                    {
                                        "tool_name": tool_name,
                                        "result": extract_tool_result_text(raw_result),
                                    },
                                )
                                if not started_tool_steps:
                                    in_model_turn = False
                                    step_text_parts = []
                                    response_delta_steps.clear()
                                    self._safe_emit(
                                        event_callback,
                                        "agent_turn_start",
                                        {"turn": "awaiting_model", "session_id": session_id},
                                    )

                    elif event_kind == "result":
                        res = payload.get("result")
                        if not isinstance(res, Mapping):
                            raise ProviderError(
                                f"Malformed Antigravity CLI result for agent '{agent.name}'."
                            )
                        res_conv_id = res.get("conversation_id")
                        if isinstance(res_conv_id, str) and res_conv_id:
                            session_id = res_conv_id
                            if not disable_tools:
                                self._session_ids[agent.name] = session_id

                        if res.get("structured_output") is not None:
                            structured_output = res.get("structured_output")
                        if isinstance(res.get("response"), str):
                            result_response = res["response"]

                        parsed_res_usage = _parse_usage_dict(res.get("usage"))
                        if parsed_res_usage is not None:
                            result_usage = parsed_res_usage

                        status = str(res.get("status") or "")
                        finished_reason = str(res.get("finished_reason") or "")
                        if finished_reason == "interrupted":
                            interrupted = True
                        elif status != "SUCCESS" or finished_reason == "error":
                            err_detail = str(
                                res.get("error")
                                or res.get("error_message")
                                or res.get("response")
                                or "unknown error"
                            ).strip()
                            await self._terminate_process(proc)
                            raise ProviderError(
                                f"Antigravity CLI failed for agent '{agent.name}': {err_detail}",
                                suggestion=_classify_cli_error_suggestion(
                                    err_detail, backend=self._backend
                                ),
                                is_retryable=_is_retryable_message(err_detail),
                            )
                        seen_result = True

                    elif event_kind == "error":
                        err_obj = payload.get("error")
                        if isinstance(err_obj, Mapping):
                            err_detail = str(
                                err_obj.get("message") or err_obj.get("short_error") or err_obj
                            )
                        else:
                            err_detail = str(err_obj or payload)
                        await self._terminate_process(proc)
                        raise ProviderError(
                            f"Antigravity CLI error for agent '{agent.name}': {err_detail}",
                            suggestion=_classify_cli_error_suggestion(
                                err_detail, backend=self._backend
                            ),
                            is_retryable=_is_retryable_message(err_detail),
                        )

                    if interrupt_signal is not None and interrupt_signal.is_set():
                        await self._terminate_process(proc)
                        interrupted = True
                        break

                if not interrupted:
                    stderr_bytes, interrupted = await self._await_with_guards(
                        self._finish_process(proc, stderr_task),
                        agent_name=agent.name,
                        max_session_seconds=max_session_seconds,
                        deadline=deadline,
                        turn_count=turn_count,
                        interrupt_signal=interrupt_signal,
                    )
                    if interrupted:
                        await self._terminate_process(proc)
                    elif proc.returncode != 0 or not seen_result:
                        stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()
                        combined_parts = [
                            ln for ln in (*stderr_text.splitlines(), *non_json_lines) if ln.strip()
                        ]
                        combined = "\n".join(combined_parts).strip() or stderr_text
                        detail = (
                            combined[-_STDERR_PREVIEW_LIMIT:]
                            if combined
                            else (
                                f"agy exited with status {proc.returncode}"
                                if proc.returncode != 0
                                else "missing terminal result"
                            )
                        )
                        raise ProviderError(
                            f"Antigravity CLI did not complete successfully for agent "
                            f"'{agent.name}' (exit code {proc.returncode}): {detail}",
                            suggestion=_classify_cli_error_suggestion(
                                detail, backend=self._backend
                            ),
                            is_retryable=_is_retryable_message(detail),
                        )

            except asyncio.CancelledError:
                await self._terminate_process(proc)
                raise
            finally:
                if proc.returncode is None:
                    await self._terminate_process(proc)
                if stderr_task is not None:
                    if not stderr_task.done():
                        stderr_task.cancel()
                    with suppress(asyncio.CancelledError, Exception):
                        await stderr_task
        finally:
            if temp_ctx is not None:
                temp_ctx.cleanup()
            if guard_ctx is not None:
                guard_ctx.cleanup()

        if not interrupted and result_response:
            final_text = result_response
        elif step_text_parts:
            final_text = "".join(step_text_parts)
        else:
            final_text = "".join(all_text_parts) or result_response or ""

        effective_usage = result_usage if result_usage is not None else running_usage
        return _TurnOutcome(
            final_text=final_text,
            structured_output=None if interrupted else structured_output,
            interrupted=interrupted,
            turn_count=turn_count,
            session_id=session_id,
            resolved_model=resolved_model,
            usage=effective_usage,
        )

    async def _resolve_content(
        self,
        outcome: _TurnOutcome,
        *,
        cli_path: str,
        agent: AgentDef,
        model_name: str,
        effort: str | None,
        json_schema: dict[str, Any] | None,
        prompt_schema: dict[str, Any] | None,
        disable_tools: bool,
        max_session_seconds: float | None,
        deadline: float | None,
        event_callback: EventCallback | None,
        interrupt_signal: asyncio.Event | None,
        initial_prompt: str,
        subprocess_env: dict[str, str] | None = None,
    ) -> tuple[dict[str, Any], str, _UsageSnapshot, str | None, bool]:
        """Validate structured output, running in-session recovery turns on failure."""
        raw = outcome.final_text
        total_usage = outcome.usage
        session_id = outcome.session_id

        if not agent.output:
            return {"response": raw}, raw, total_usage, session_id, outcome.interrupted

        attempt = 0
        current_raw = raw
        current_structured = outcome.structured_output
        turn_count = outcome.turn_count
        last_error: Exception | None = None

        while attempt <= _MAX_PARSE_RECOVERY_ATTEMPTS:
            try:
                if current_structured is not None:
                    if isinstance(current_structured, str):
                        parsed: Any = parse_json_output(current_structured)
                    else:
                        parsed = current_structured
                else:
                    parsed = parse_json_output(current_raw)
                normalized = normalize_agent_output(parsed, agent.output)
                validate_output(normalized, agent.output)
                return normalized, current_raw, total_usage, session_id, outcome.interrupted
            except ValidationError as exc:
                last_error = exc
                is_schema_failure = not isinstance(
                    getattr(exc, "__cause__", None), json.JSONDecodeError
                )
            except Exception as exc:  # pragma: no cover - defensive
                last_error = exc
                is_schema_failure = False

            if outcome.interrupted:
                return {"response": current_raw}, current_raw, total_usage, session_id, True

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
            if current_structured is not None:
                recovery_input = (
                    current_structured
                    if isinstance(current_structured, str)
                    else json.dumps(current_structured, ensure_ascii=False)
                )
            else:
                recovery_input = current_raw
            recovery_prompt = build_parse_recovery_prompt(
                str(last_error),
                recovery_input,
                prompt_schema or {},
                is_schema_failure=is_schema_failure,
            )
            # A fresh isolated agent is required when tools are disabled: the
            # CLI's persistence of custom-agent restrictions is not guaranteed.
            if disable_tools:
                recovery_prompt = f"{initial_prompt}\n\n{recovery_prompt}"
            retry_outcome = await self._run_cli_turn(
                cli_path,
                recovery_prompt,
                agent=agent,
                model_name=model_name,
                effort=effort,
                json_schema=json_schema,
                conversation_id=None if disable_tools else session_id,
                disable_tools=disable_tools,
                max_session_seconds=max_session_seconds,
                deadline=deadline,
                interrupt_signal=interrupt_signal,
                event_callback=event_callback,
                subprocess_env=subprocess_env,
                starting_turn_count=turn_count,
            )
            total_usage = total_usage.add(retry_outcome.usage)
            if retry_outcome.session_id is not None:
                session_id = retry_outcome.session_id
            if retry_outcome.interrupted:
                partial_raw = retry_outcome.final_text or current_raw
                return {"response": partial_raw}, partial_raw, total_usage, session_id, True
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

    async def execute(
        self,
        agent: AgentDef,
        context: dict[str, Any],
        rendered_prompt: str,
        tools: list[str] | None = None,
        interrupt_signal: asyncio.Event | None = None,
        event_callback: EventCallback | None = None,
    ) -> AgentOutput:
        """Execute an agent via the local ``agy`` CLI.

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
            ProviderError: On CLI errors, missing binary, timeouts, or unsupported tools.
            ValidationError: On invalid reasoning effort or schema mismatch after recovery.
        """
        model_name = agent.model or self._default_model
        effort = self._resolve_effort(agent, model_name)
        disable_tools = self._resolve_disable_tools(tools, agent)

        json_schema: dict[str, Any] | None = None
        prompt_schema: dict[str, Any] | None = None
        if agent.output:
            json_schema = self._build_json_schema(agent.output)
            prompt_schema = self._build_prompt_schema(agent.output)

        cli_path = self._require_cli_path()
        subprocess_env = await self._prepare_subprocess_env()
        resume_session_id = self._resume_session_ids.pop(agent.name, None)
        if disable_tools:
            # Never resume an unverified custom-agent conversation, including
            # IDs restored from checkpoints written by older provider versions.
            resume_session_id = None
            self._session_ids.pop(agent.name, None)

        full_prompt = rendered_prompt
        # When ``disable_tools`` creates a fresh ``conductor-notools`` agent,
        # ``agent.system_prompt`` is placed in that agent's Markdown body. In
        # tool-enabled runs, prepend system instructions.
        if agent.system_prompt and not disable_tools:
            full_prompt = (
                f"<system_instructions>\n{agent.system_prompt}\n</system_instructions>\n\n"
                f"{full_prompt}"
            )
        if json_schema is not None:
            full_prompt = (
                f"{full_prompt}\n\n"
                "Populate every field of the structured output with the complete "
                "requested content directly (not a summary of what you did)."
            )

        max_session_seconds = (
            agent.max_session_seconds
            if agent.max_session_seconds is not None
            else self._max_session_seconds
        )
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max_session_seconds if max_session_seconds is not None else None

        if resume_session_id is not None:
            self._session_ids[agent.name] = resume_session_id

        try:
            outcome = await self._run_cli_turn(
                cli_path,
                full_prompt,
                agent=agent,
                model_name=model_name,
                effort=effort,
                json_schema=json_schema,
                conversation_id=resume_session_id,
                disable_tools=disable_tools,
                max_session_seconds=max_session_seconds,
                deadline=deadline,
                interrupt_signal=interrupt_signal,
                event_callback=event_callback,
                subprocess_env=subprocess_env,
            )
            content, final_raw, usage, session_id, partial = await self._resolve_content(
                outcome,
                cli_path=cli_path,
                agent=agent,
                model_name=model_name,
                effort=effort,
                json_schema=json_schema,
                prompt_schema=prompt_schema,
                disable_tools=disable_tools,
                max_session_seconds=max_session_seconds,
                deadline=deadline,
                event_callback=event_callback,
                interrupt_signal=interrupt_signal,
                initial_prompt=full_prompt,
                subprocess_env=subprocess_env,
            )
        except (ProviderError, ValidationError):
            raise
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            raise ProviderError(
                f"Antigravity execution failed for agent '{agent.name}': {exc}",
                suggestion=_classify_cli_error_suggestion(str(exc), backend=self._backend),
                is_retryable=_is_retryable_message(str(exc)),
            ) from exc

        return AgentOutput(
            content=content,
            raw_response=final_raw,
            tokens_used=usage.tokens_used,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cache_read_tokens=usage.cache_read_tokens,
            model=outcome.resolved_model or model_name,
            partial=partial,
            session_id=None if disable_tools else session_id,
        )
