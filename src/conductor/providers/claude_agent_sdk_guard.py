"""Opt-in PreToolUse guard for the claude-agent-sdk provider.

The ``claude`` CLI that the SDK spawns grants agents its full tool preset with
permission prompts bypassed. A workflow that must keep its agents to their
inputs sets these run-scoped environment variables (the same contract as the
antigravity provider's ``CONDUCTOR_ANTIGRAVITY_*`` guard):

- ``CONDUCTOR_CLAUDE_AGENT_SDK_OFFLINE`` (truthy) denies the web and MCP tools
  and shell commands that reach the network;
- ``CONDUCTOR_CLAUDE_AGENT_SDK_DENY_PATHS`` (a JSON array of regular
  expressions) denies any tool call whose path, file, directory, cwd, command,
  target, URL or glob arguments match one of them;
- ``CONDUCTOR_CLAUDE_AGENT_SDK_ALLOW_COMMANDS`` (a JSON array of regular
  expressions) exempts a ``Bash`` command from the offline network check when
  the whole command matches one of them and holds no shell operator,
  redirection or substitution (deny paths still apply);
- ``CONDUCTOR_CLAUDE_AGENT_SDK_GUARD_LOG`` (a file path) appends one JSON line
  per checked tool call: the tool, its path-like arguments in full, the
  decision and the rule that decided.

The hook is an in-process SDK callback registered for every tool, so it also
covers sub-agents the CLI starts. The provider saves the settings in its
checkpoint state so a resumed run keeps them.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from conductor.exceptions import ProviderError

OFFLINE_ENV_VAR: Final[str] = "CONDUCTOR_CLAUDE_AGENT_SDK_OFFLINE"
DENY_PATHS_ENV_VAR: Final[str] = "CONDUCTOR_CLAUDE_AGENT_SDK_DENY_PATHS"
ALLOW_COMMANDS_ENV_VAR: Final[str] = "CONDUCTOR_CLAUDE_AGENT_SDK_ALLOW_COMMANDS"
GUARD_LOG_ENV_VAR: Final[str] = "CONDUCTOR_CLAUDE_AGENT_SDK_GUARD_LOG"

_NETWORK_TOOLS: Final[frozenset[str]] = frozenset(
    {"WebFetch", "WebSearch", "ListMcpResourcesTool", "ReadMcpResourceTool"}
)
_SHELL_TOOLS: Final[frozenset[str]] = frozenset({"Bash"})
_NETWORK_PROGRAMS: Final[frozenset[str]] = frozenset(
    {"gh", "curl", "wget", "ssh", "scp", "sftp", "ftp", "telnet", "nc", "ncat", "rsync"}
)
_GIT_NETWORK: Final[frozenset[str]] = frozenset(
    {"fetch", "pull", "clone", "ls-remote", "push", "remote"}
)
_PREFIXES: Final[frozenset[str]] = frozenset(
    {"sudo", "env", "time", "nohup", "exec", "xargs", "command", "timeout"}
)
_SHELL_OPERATOR: Final[re.Pattern[str]] = re.compile(r"[;&|<>`\n\r]|\$[({]")
_SEGMENT_SPLIT: Final[re.Pattern[str]] = re.compile(r"[;&|\n`()]|\$\(")
_URL: Final[re.Pattern[str]] = re.compile(r"\b(?:https?|ftp)://")
_PATH_KEY: Final[re.Pattern[str]] = re.compile(
    r"path|file|dir|cwd|command|target|uri|url|glob", re.I
)
# ``pattern`` is a path glob for Glob but a content regex for Grep, so it is
# checked only for the tools that take a path pattern.
_PATH_PATTERN_TOOLS: Final[frozenset[str]] = frozenset({"Glob"})
NETWORK_REASON: Final[str] = (
    "Network access is disabled for this workflow run: no web search, URL "
    "fetch, MCP or network commands. Work only from local files."
)
DENY_REASON: Final[str] = (
    "This location is off limits for this workflow run (deny pattern {index}). "
    "Work only from the inputs the task lists."
)


def _validate_patterns(value: Any, source: str) -> list[str]:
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
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except ValueError as exc:
        raise ProviderError(f"{name} is not valid JSON: {exc}") from exc
    return _validate_patterns(value, name)


def _network_command(command: str) -> bool:
    """Whether a shell command line names a URL or runs a network program."""
    if _URL.search(command):
        return True
    for segment in _SEGMENT_SPLIT.split(command):
        words = segment.split()
        while words and (words[0] in _PREFIXES or "=" in words[0] or words[0].isdigit()):
            words = words[1:]
        if not words:
            continue
        program = words[0].rsplit("/", 1)[-1].strip("'\"")
        if program in _NETWORK_PROGRAMS:
            return True
        if program == "git":
            rest = words[1:]
            while rest and rest[0].startswith("-"):
                rest = rest[2:] if rest[0] in {"-C", "-c"} else rest[1:]
            if rest and rest[0] in _GIT_NETWORK:
                return True
    return False


def _path_values(value: Any, key: str = "") -> Iterator[str]:
    if isinstance(value, dict):
        for k, v in value.items():
            yield from _path_values(v, str(k))
    elif isinstance(value, list):
        for v in value:
            yield from _path_values(v, key)
    elif isinstance(value, str) and _PATH_KEY.search(key):
        yield value


def checked_values(tool: str, args: dict[str, Any]) -> list[str]:
    """The arguments of one tool call that the deny patterns are matched against."""
    values = list(_path_values(args))
    if tool in _PATH_PATTERN_TOOLS and isinstance(args.get("pattern"), str):
        values.append(args["pattern"])
    return values


@dataclass(slots=True)
class ToolGuard:
    """Run-scoped tool-call guard settings and the decision they make."""

    offline: bool = False
    deny_paths: list[str] = field(default_factory=list)
    allow_commands: list[str] = field(default_factory=list)
    log_path: str | None = None
    _deny: list[re.Pattern[str]] = field(init=False, default_factory=list)
    _allow: list[re.Pattern[str]] = field(init=False, default_factory=list)

    def __post_init__(self) -> None:
        self._deny = [re.compile(p) for p in self.deny_paths]
        self._allow = [re.compile(p) for p in self.allow_commands]

    @classmethod
    def from_env(cls, saved: dict[str, Any] | None = None) -> ToolGuard:
        """Settings from the environment, merged over a checkpoint's saved ones."""
        saved = saved or {}
        offline_raw = (os.environ.get(OFFLINE_ENV_VAR) or "").strip().lower()
        saved_log = saved.get("guard_log")
        if saved_log is not None and not isinstance(saved_log, str):
            raise ProviderError("Invalid claude-agent-sdk checkpoint guard_log")
        env_log = (os.environ.get(GUARD_LOG_ENV_VAR) or "").strip()
        return cls(
            offline=bool(saved.get("offline")) or offline_raw in {"1", "true", "yes", "on"},
            deny_paths=list(
                dict.fromkeys(
                    [
                        *_validate_patterns(
                            saved.get("deny_paths", []),
                            "claude-agent-sdk checkpoint deny_paths",
                        ),
                        *_patterns_from_env(DENY_PATHS_ENV_VAR),
                    ]
                )
            ),
            allow_commands=list(
                dict.fromkeys(
                    [
                        *_validate_patterns(
                            saved.get("allow_commands", []),
                            "claude-agent-sdk checkpoint allow_commands",
                        ),
                        *_patterns_from_env(ALLOW_COMMANDS_ENV_VAR),
                    ]
                )
            ),
            log_path=str(Path(env_log).expanduser().absolute()) if env_log else saved_log or None,
        )

    @property
    def active(self) -> bool:
        """Whether any guard is set (a log alone records without denying)."""
        return self.offline or bool(self.deny_paths) or bool(self.log_path)

    def state(self) -> dict[str, Any]:
        """Checkpoint state: the settings, never credentials."""
        state: dict[str, Any] = {}
        if self.offline:
            state["offline"] = True
        if self.deny_paths:
            state["deny_paths"] = list(self.deny_paths)
        if self.allow_commands:
            state["allow_commands"] = list(self.allow_commands)
        if self.log_path:
            state["guard_log"] = self.log_path
        return state

    def decide(self, tool: str, args: dict[str, Any]) -> tuple[str, str | None, str]:
        """Return ``(decision, reason, kind)``; ``kind`` names the rule that decided."""
        for value in checked_values(tool, args):
            for index, pattern in enumerate(self._deny, 1):
                if pattern.search(value):
                    return "deny", DENY_REASON.format(index=index), f"deny-path:{index}"
        if self.offline:
            if tool in _NETWORK_TOOLS or tool.startswith("mcp__"):
                return "deny", NETWORK_REASON, "network"
            if tool in _SHELL_TOOLS:
                command = str(args.get("command") or "")
                if not _SHELL_OPERATOR.search(command) and any(
                    p.fullmatch(command.strip()) for p in self._allow
                ):
                    return "allow", None, "allowed-command"
                if _network_command(command):
                    return "deny", NETWORK_REASON, "network"
        return "allow", None, ""

    def log(self, tool: str, args: dict[str, Any], decision: str, kind: str, agent: str) -> None:
        if not self.log_path:
            return
        record = {
            "tool": tool,
            "values": [value[:4000] for value in checked_values(tool, args)][:20],
            "decision": decision,
            "kind": kind,
            "agent": agent,
        }
        try:
            with open(self.log_path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(record) + "\n")
        except OSError:
            pass

    def hook(self, agent: str) -> Any:
        """An SDK ``PreToolUse`` callback that applies this guard for ``agent``."""

        async def pre_tool_use(
            input_data: dict[str, Any], tool_use_id: str | None, context: Any
        ) -> dict[str, Any]:
            tool = str(input_data.get("tool_name") or "")
            args = input_data.get("tool_input") or {}
            if not isinstance(args, dict):
                args = {}
            decision, reason, kind = self.decide(tool, args)
            self.log(tool, args, decision, kind, agent)
            if decision != "deny":
                return {}
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": reason or "",
                }
            }

        return pre_tool_use
