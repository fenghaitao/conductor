"""Tests for the claude-agent-sdk provider's opt-in PreToolUse guard."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

pytest.importorskip(
    "claude_agent_sdk",
    reason="claude-agent-sdk not installed (install with: uv sync --extra claude-agent-sdk)",
)

from claude_agent_sdk import ResultMessage  # noqa: E402

from conductor.config.schema import AgentDef  # noqa: E402
from conductor.exceptions import ProviderError  # noqa: E402
from conductor.providers.claude_agent_sdk import ClaudeAgentSdkProvider  # noqa: E402
from conductor.providers.claude_agent_sdk_guard import (  # noqa: E402
    ALLOW_COMMANDS_ENV_VAR,
    DENY_PATHS_ENV_VAR,
    GUARD_LOG_ENV_VAR,
    NETWORK_REASON,
    OFFLINE_ENV_VAR,
    ToolGuard,
)

GUARD_VARS = (OFFLINE_ENV_VAR, DENY_PATHS_ENV_VAR, ALLOW_COMMANDS_ENV_VAR, GUARD_LOG_ENV_VAR)


@pytest.fixture(autouse=True)
def _clean_guard_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in GUARD_VARS:
        monkeypatch.delenv(name, raising=False)


def _run_hook(guard: ToolGuard, tool: str, args: dict) -> dict:
    return asyncio.run(guard.hook("probe")({"tool_name": tool, "tool_input": args}, "id-1", None))


class TestDecide:
    def test_deny_paths_cover_file_path_bash_command_and_glob_pattern(self) -> None:
        guard = ToolGuard(deny_paths=[r"(^|[^\w.-])secret(?![\w.-])"])
        assert guard.decide("Read", {"file_path": "/w/secret/doc.md"})[2] == "deny-path:1"
        assert guard.decide("Bash", {"command": "cat /w/secret/doc.md"})[0] == "deny"
        assert guard.decide("Glob", {"pattern": "/w/secret/**"})[0] == "deny"
        assert guard.decide("Grep", {"pattern": "x", "path": "/w/secret"})[0] == "deny"
        assert guard.decide("Read", {"file_path": "/w/secretive/doc.md"})[0] == "allow"

    def test_grep_content_pattern_is_not_a_path(self) -> None:
        guard = ToolGuard(deny_paths=[r"secret"])
        assert guard.decide("Grep", {"pattern": "secret", "path": "/w/src"})[0] == "allow"

    def test_offline_denies_web_mcp_and_network_commands(self) -> None:
        guard = ToolGuard(offline=True)
        for tool, args in [
            ("WebFetch", {"url": "https://example.com", "prompt": "x"}),
            ("WebSearch", {"query": "x"}),
            ("mcp__server__tool", {}),
            ("Bash", {"command": "curl -s https://example.com"}),
            ("Bash", {"command": "cd /w && git -C /w fetch origin"}),
            ("Bash", {"command": "env A=1 ssh host"}),
        ]:
            assert guard.decide(tool, args) == ("deny", NETWORK_REASON, "network"), tool
        assert guard.decide("Bash", {"command": "git -C /w log --oneline"})[0] == "allow"

    def test_offline_off_allows_network(self) -> None:
        assert ToolGuard().decide("WebFetch", {"url": "https://example.com"})[0] == "allow"

    def test_allowed_command_skips_network_check_but_not_deny_paths(self) -> None:
        guard = ToolGuard(
            offline=True,
            deny_paths=[r"secret"],
            allow_commands=[r"follow --url https://docs\.example\.com/\S+"],
        )
        ok = "follow --url https://docs.example.com/page"
        assert guard.decide("Bash", {"command": ok}) == ("allow", None, "allowed-command")
        assert guard.decide("Bash", {"command": ok + "; curl x"})[2] == "network"
        assert guard.decide("Bash", {"command": ok + "/secret"})[0] == "deny"


class TestHookAndLog:
    def test_hook_denies_with_reason_and_logs_every_call(self, tmp_path: Path) -> None:
        log = tmp_path / "guard-log.jsonl"
        guard = ToolGuard(deny_paths=[r"secret"], log_path=str(log))
        denied = _run_hook(guard, "Read", {"file_path": "/w/secret/a"})
        assert denied["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert "off limits" in denied["hookSpecificOutput"]["permissionDecisionReason"]
        assert _run_hook(guard, "Read", {"file_path": "/w/ok/a"}) == {}
        records = [json.loads(line) for line in log.read_text().splitlines()]
        assert [(r["tool"], r["decision"], r["kind"], r["agent"]) for r in records] == [
            ("Read", "deny", "deny-path:1", "probe"),
            ("Read", "allow", "", "probe"),
        ]
        assert records[0]["values"] == ["/w/secret/a"]


class TestEnvironmentAndCheckpoint:
    def test_from_env_reads_all_settings(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv(OFFLINE_ENV_VAR, "yes")
        monkeypatch.setenv(DENY_PATHS_ENV_VAR, json.dumps(["a", "b"]))
        monkeypatch.setenv(ALLOW_COMMANDS_ENV_VAR, json.dumps(["c"]))
        monkeypatch.setenv(GUARD_LOG_ENV_VAR, str(tmp_path / "g.jsonl"))
        guard = ToolGuard.from_env()
        assert guard.state() == {
            "offline": True,
            "deny_paths": ["a", "b"],
            "allow_commands": ["c"],
            "guard_log": str(tmp_path / "g.jsonl"),
        }

    def test_invalid_patterns_are_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(DENY_PATHS_ENV_VAR, json.dumps(["("]))
        with pytest.raises(ProviderError, match="invalid regular expression"):
            ToolGuard.from_env()
        monkeypatch.setenv(DENY_PATHS_ENV_VAR, "not json")
        with pytest.raises(ProviderError, match="not valid JSON"):
            ToolGuard.from_env()

    def test_checkpoint_settings_survive_resume_and_merge_with_env(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        saved = {"offline": True, "deny_paths": ["a"], "guard_log": "/w/g.jsonl"}
        monkeypatch.setenv(DENY_PATHS_ENV_VAR, json.dumps(["a", "b"]))
        guard = ToolGuard.from_env(saved)
        assert guard.offline and guard.deny_paths == ["a", "b"]
        assert guard.log_path == "/w/g.jsonl"

    @patch("conductor.providers.claude_agent_sdk.CLAUDE_AGENT_SDK_AVAILABLE", True)
    def test_provider_checkpoint_state(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert ClaudeAgentSdkProvider().get_checkpoint_state() == {}
        monkeypatch.setenv(OFFLINE_ENV_VAR, "1")
        assert ClaudeAgentSdkProvider().get_checkpoint_state() == {
            "claude-agent-sdk": {"offline": True}
        }
        resumed = ClaudeAgentSdkProvider(checkpoint_state={"deny_paths": ["x"]})
        assert resumed.get_checkpoint_state()["claude-agent-sdk"]["deny_paths"] == ["x"]


class TestProviderWiring:
    async def _options(self, tools: list[str] | None = None) -> Mock:
        captured: dict = {}

        def fake_options(**kwargs):
            captured.update(kwargs)
            return Mock(**kwargs)

        async def fake_query(**kwargs):
            yield ResultMessage(
                subtype="success",
                duration_ms=1,
                duration_api_ms=1,
                is_error=False,
                num_turns=1,
                session_id="s",
                result="ok",
                usage={"input_tokens": 1, "output_tokens": 1},
            )

        with (
            patch("conductor.providers.claude_agent_sdk.ClaudeAgentOptions", fake_options),
            patch("conductor.providers.claude_agent_sdk.query", fake_query),
        ):
            provider = ClaudeAgentSdkProvider()
            agent = AgentDef(name="probe", prompt="x")
            await provider.execute(agent=agent, context={}, rendered_prompt="x", tools=tools)
        return captured

    async def test_no_hook_without_guard_settings(self) -> None:
        assert (await self._options())["hooks"] is None

    async def test_hook_registered_for_every_tool_when_guarded(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(DENY_PATHS_ENV_VAR, json.dumps(["secret"]))
        hooks = (await self._options())["hooks"]
        (matcher,) = hooks["PreToolUse"]
        assert matcher.matcher is None and len(matcher.hooks) == 1
        decision = await matcher.hooks[0](
            {"tool_name": "Read", "tool_input": {"file_path": "/secret/a"}}, "id", None
        )
        assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"

    async def test_no_hook_for_an_agent_without_tools(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(OFFLINE_ENV_VAR, "1")
        assert (await self._options(tools=[]))["hooks"] is None
