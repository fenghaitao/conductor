"""Unit tests for the AntigravityProvider CLI implementation.

Exercises ``AntigravityProvider`` against lightweight ``asyncio`` subprocess
doubles emitting the exact NDJSON ``stream-json`` wire protocol produced by
``agy --output-format stream-json``, so the suite runs offline without needing
``agy`` installed in CI.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from conductor.config.schema import AgentDef, OutputField, ReasoningConfig
from conductor.exceptions import ProviderError, ValidationError
from conductor.executor.agent import AgentExecutor
from conductor.providers import antigravity as agy_mod
from conductor.providers.antigravity import AntigravityProvider, find_agy_cli


class _FakeStdout:
    """Async line reader yielding pre-baked NDJSON events."""

    def __init__(
        self,
        lines: list[dict[str, Any] | str],
        *,
        delay_per_line: float = 0.0,
        interrupt_after_line: tuple[int, asyncio.Event] | None = None,
    ) -> None:
        self._lines: list[bytes] = [
            (item if isinstance(item, str) else json.dumps(item)).encode("utf-8") + b"\n"
            for item in lines
        ]
        self._idx = 0
        self._delay = delay_per_line
        self._interrupt_after = interrupt_after_line

    async def readline(self) -> bytes:
        if self._delay:
            await asyncio.sleep(self._delay)
        if self._idx >= len(self._lines):
            return b""
        line = self._lines[self._idx]
        if self._interrupt_after is not None and self._idx == self._interrupt_after[0]:
            self._interrupt_after[1].set()
        self._idx += 1
        return line


class _FakeStderr:
    def __init__(self, text: str = "") -> None:
        self._data = text.encode("utf-8")

    async def read(self, n: int = -1) -> bytes:
        if n < 0:
            n = len(self._data)
        chunk, self._data = self._data[:n], self._data[n:]
        return chunk


class _FakeStdin:
    def __init__(self) -> None:
        self.buffer = bytearray()
        self.closed = False

    def write(self, data: bytes) -> None:
        self.buffer.extend(data)

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True


class _FakeProcess:
    """Minimal ``asyncio.subprocess.Process`` double."""

    def __init__(
        self,
        events: list[dict[str, Any] | str],
        *,
        returncode: int = 0,
        stderr: str = "",
        delay_per_line: float = 0.0,
        interrupt_after_line: tuple[int, asyncio.Event] | None = None,
    ) -> None:
        self.stdout = _FakeStdout(
            events,
            delay_per_line=delay_per_line,
            interrupt_after_line=interrupt_after_line,
        )
        self.stderr = _FakeStderr(stderr)
        self.stdin = _FakeStdin()
        self._exit_code = returncode
        self.returncode: int | None = None
        self.signals: list[int] = []
        self.terminated = False
        self.killed = False

    def send_signal(self, sig: int) -> None:
        self.signals.append(sig)
        self.terminated = True
        self.returncode = -sig

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = -15

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9

    async def wait(self) -> int:
        if self.returncode is None:
            self.returncode = self._exit_code
        return self.returncode


class _SubprocessRecorder:
    """Captures ``create_subprocess_exec`` calls and snapshots any ``--add-dir`` files."""

    def __init__(self, processes: list[_FakeProcess | Exception]) -> None:
        self._processes = list(processes)
        self.calls: list[dict[str, Any]] = []
        self.spawned: list[_FakeProcess] = []

    async def __call__(self, *cmd: str, **kwargs: Any) -> _FakeProcess:
        notools_md: str | None = None
        for arg in cmd:
            if arg.startswith("--add-dir="):
                agent_file = (
                    Path(arg.removeprefix("--add-dir="))
                    / ".agents"
                    / "agents"
                    / "conductor-notools.md"
                )
                if agent_file.is_file():
                    notools_md = agent_file.read_text(encoding="utf-8")

        offline_hooks: dict[str, Any] | None = None
        offline_script: Path | None = None
        for arg in cmd:
            if arg.startswith("--add-dir="):
                hooks_file = Path(arg.removeprefix("--add-dir=")) / ".agents" / "hooks.json"
                if hooks_file.is_file():
                    offline_hooks = json.loads(hooks_file.read_text(encoding="utf-8"))
                    copy = Path(tempfile.mkdtemp())
                    for name in ("conductor_guard_hook.py", "conductor_guard.json"):
                        (copy / name).write_text((hooks_file.parent / name).read_text())
                    offline_script = copy / "conductor_guard_hook.py"

        self.calls.append(
            {
                "cmd": list(cmd),
                "cwd": kwargs.get("cwd"),
                "limit": kwargs.get("limit"),
                "notools_md": notools_md,
                "offline_hooks": offline_hooks,
                "offline_script": offline_script,
            }
        )
        nxt = self._processes.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        self.spawned.append(nxt)
        return nxt


def _std_events(
    text: str = "done",
    *,
    conv_id: str = "conv_001",
    model: str = "gemini-3.8-flash",
    structured_output: Any = None,
    input_tokens: int = 120,
    output_tokens: int = 30,
    cache_read_tokens: int = 20,
) -> list[dict[str, Any]]:
    total = input_tokens + output_tokens
    usage = {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "thinking_tokens": 10,
        "cache_read_tokens": cache_read_tokens,
        "total_tokens": total,
    }
    res_payload: dict[str, Any] = {
        "conversation_id": conv_id,
        "status": "SUCCESS",
        "response": text,
        "num_turns": 1,
        "usage": usage,
    }
    if structured_output is not None:
        res_payload["structured_output"] = structured_output
    return [
        {
            "event": "init",
            "conversation_id": conv_id,
            "init": {"model": model, "cwd": "/tmp", "permission_mode": "always-proceed"},
        },
        {
            "event": "step_update",
            "step_update": {
                "conversation_id": conv_id,
                "step_index": 0,
                "state": "DONE",
                "step_type": "user_input",
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "conversation_id": conv_id,
                "step_index": 1,
                "state": "DONE",
                "step_type": "agent_response",
                "text_delta": text,
                "usage": usage,
            },
        },
        {"event": "result", "result": res_payload},
    ]


@pytest.fixture
def cli_stub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Provide a dummy ``agy`` binary via ``ANTIGRAVITY_CLI_PATH``."""
    fake_agy = tmp_path / "agy"
    fake_agy.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_agy.chmod(0o755)
    monkeypatch.setenv("ANTIGRAVITY_CLI_PATH", str(fake_agy))
    return fake_agy


def _agent(**kwargs: Any) -> AgentDef:
    base: dict[str, Any] = {"name": "analyst", "prompt": "Inspect the module."}
    base.update(kwargs)
    return AgentDef(**base)


class TestCliDiscoveryAndValidation:
    async def test_validate_connection_honors_cli_env_var(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        binary = tmp_path / "agy"
        binary.write_text("#!/bin/sh\n", encoding="utf-8")
        binary.chmod(0o755)
        provider = AntigravityProvider()

        monkeypatch.setenv("ANTIGRAVITY_CLI_PATH", str(binary))
        assert await provider.validate_connection() is True

        monkeypatch.setenv("ANTIGRAVITY_CLI_PATH", str(tmp_path / "missing-agy"))
        assert await provider.validate_connection() is False

    async def test_validate_connection_uses_which_and_home_fallback(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("ANTIGRAVITY_CLI_PATH", raising=False)
        provider = AntigravityProvider()

        with patch("shutil.which", return_value="/usr/local/bin/agy"):
            assert await provider.validate_connection() is True

        local_agy = tmp_path / ".local" / "bin" / "agy"
        local_agy.parent.mkdir(parents=True)
        local_agy.write_text("#!/bin/sh\n", encoding="utf-8")
        local_agy.chmod(0o755)
        with (
            patch("shutil.which", return_value=None),
            patch("pathlib.Path.home", return_value=tmp_path),
        ):
            assert find_agy_cli() == str(local_agy)
            assert await provider.validate_connection() is True

        empty_home = tmp_path / "empty-home"
        empty_home.mkdir()
        with (
            patch("shutil.which", return_value=None),
            patch("pathlib.Path.home", return_value=empty_home),
            patch.object(Path, "is_file", return_value=False),
        ):
            assert await provider.validate_connection() is False

    async def test_execute_raises_clear_error_when_cli_missing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ANTIGRAVITY_CLI_PATH", "/nonexistent/agy")
        provider = AntigravityProvider()
        with pytest.raises(ProviderError, match="Antigravity CLI \\('agy'\\) not found") as exc:
            await provider.execute(_agent(), {}, "Hello")
        assert exc.value.suggestion is not None
        assert "agy" in exc.value.suggestion


class TestConfigurationAndCapabilities:
    async def test_working_dir_system_prompt_and_usage_forwarded(
        self, cli_stub: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        engine_dir = tmp_path / "engine"
        workspace_dir = tmp_path / "workspace"
        engine_dir.mkdir()
        workspace_dir.mkdir()
        monkeypatch.chdir(engine_dir)

        recorder = _SubprocessRecorder(
            [_FakeProcess(_std_events("done", model="gemini-4-hydrogen"))]
        )
        with patch("asyncio.create_subprocess_exec", new=recorder):
            provider = AntigravityProvider(model="gemini-4-hydrogen")
            agent = _agent(
                working_dir="{{ workflow.input.ws }}",
                system_prompt="Focus on {{ workflow.input.focus }}.",
            )
            output = await AgentExecutor(provider).execute(
                agent,
                {"workflow": {"input": {"ws": "../workspace", "focus": "correctness"}}},
            )

        call = recorder.calls[0]
        cmd = call["cmd"]
        assert cmd[0] == str(cli_stub)
        assert "--output-format" in cmd
        assert "stream-json" in cmd
        assert "--disable-slash-commands" in cmd
        assert "--model=gemini-4-hydrogen" in cmd
        assert "--dangerously-skip-permissions" in cmd
        print_arg = next(a for a in cmd if a.startswith("--print="))
        assert "<system_instructions>\nFocus on correctness.\n</system_instructions>" in print_arg
        assert Path(call["cwd"]).samefile(workspace_dir)

        assert output.content == {"response": "done"}
        assert output.model == "gemini-4-hydrogen"
        assert output.input_tokens == 120
        assert output.output_tokens == 30
        assert output.tokens_used == 150
        assert output.cache_read_tokens == 20
        assert output.session_id == "conv_001"

    @pytest.mark.parametrize("effort", ["low", "medium", "high", "xhigh"])
    async def test_reasoning_effort_maps_to_cli_flag(self, cli_stub: Path, effort: str) -> None:
        recorder = _SubprocessRecorder([_FakeProcess(_std_events("ok"))])
        with patch("asyncio.create_subprocess_exec", new=recorder):
            provider = AntigravityProvider()
            agent = _agent(reasoning=ReasoningConfig(effort=effort))  # type: ignore[arg-type]
            await provider.execute(agent, {}, "prompt")

        assert f"--effort={effort}" in recorder.calls[0]["cmd"]

    async def test_invalid_reasoning_effort_raises_validation_error(self, cli_stub: Path) -> None:
        provider = AntigravityProvider(default_reasoning_effort="ultra")  # type: ignore[arg-type]
        with pytest.raises(ValidationError, match="does not recognise"):
            await provider.execute(_agent(), {}, "prompt")

    async def test_mcp_servers_rejected_in_provider_init(self) -> None:
        with pytest.raises(ProviderError, match="does not support workflow MCP servers"):
            AntigravityProvider(mcp_servers={"local_db": {"command": "python3"}})

    async def test_empty_tools_writes_isolated_notools_agent_and_skips_bypass_flag(
        self, cli_stub: Path
    ) -> None:
        recorder = _SubprocessRecorder([_FakeProcess(_std_events("pure text"))])
        with patch("asyncio.create_subprocess_exec", new=recorder):
            provider = AntigravityProvider()
            agent = _agent(tools=[], system_prompt="Be concise.")
            await provider.execute(agent, {}, "prompt", tools=[])

        call = recorder.calls[0]
        cmd = call["cmd"]
        assert "--agent=conductor-notools" in cmd
        assert any(a.startswith("--add-dir=") for a in cmd)
        assert "--dangerously-skip-permissions" not in cmd
        assert call["notools_md"] is not None
        assert "tools: []" in call["notools_md"]
        assert "inheritCustomizations: false" in call["notools_md"]
        assert "Be concise." in call["notools_md"]

    async def test_offline_env_adds_deny_hook_dir_for_tool_agents(
        self, cli_stub: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("CONDUCTOR_ANTIGRAVITY_OFFLINE", "1")
        recorder = _SubprocessRecorder([_FakeProcess(_std_events("ok"))])
        with patch("asyncio.create_subprocess_exec", new=recorder):
            provider = AntigravityProvider()
            await provider.execute(_agent(), {}, "prompt")

        call = recorder.calls[0]
        assert "--dangerously-skip-permissions" in call["cmd"]
        assert any(a.startswith("--add-dir=") for a in call["cmd"])
        hooks = call["offline_hooks"]
        assert hooks is not None
        (group,) = hooks["conductor-guard"]["PreToolUse"]
        assert "search_web" in group["matcher"]
        assert "run_command" in group["matcher"]
        assert provider.get_checkpoint_state()["antigravity"]["offline"] is True

        def decide(name: str, args: dict[str, Any]) -> str:
            payload = json.dumps({"toolCall": {"name": name, "args": args}})
            proc = subprocess.run(
                [sys.executable, "-I", str(call["offline_script"])],
                input=payload,
                capture_output=True,
                text=True,
                check=True,
            )
            return json.loads(proc.stdout)["decision"]

        assert decide("search_web", {"query": "x"}) == "deny"
        assert decide("read_url_content", {"Url": "https://example.com"}) == "deny"
        assert decide("browser_click_element", {}) == "deny"
        assert decide("call_mcp_tool", {}) == "deny"
        assert decide("run_command", {"CommandLine": "gh pr view 1"}) == "deny"
        assert decide("run_command", {"CommandLine": "cd a && git fetch origin"}) == "deny"
        assert decide("run_command", {"CommandLine": "curl -s https://example.com"}) == "deny"
        assert decide("run_command", {"CommandLine": "git log --oneline -3"}) == "allow"
        assert decide("run_command", {"CommandLine": "rg -n ssh src"}) == "allow"
        assert decide("run_command", {"CommandLine": "grep -rn curl src | head"}) == "allow"
        assert decide("run_command", {"CommandLine": "git -C repo show HEAD:a.md"}) == "allow"
        assert decide("run_command", {"CommandLine": "git -C repo fetch origin"}) == "deny"
        assert decide("run_command", {"CommandLine": "ls; /usr/bin/wget x"}) == "deny"
        assert decide("run_command", {"CommandLine": "echo $(gh api user)"}) == "deny"
        assert decide("run_command", {"CommandLine": "timeout 30 ssh host ls"}) == "deny"
        assert decide("view_file", {"Path": "/a"}) == "allow"

    async def test_offline_off_by_default_and_skipped_for_toolless_agents(
        self, cli_stub: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("CONDUCTOR_ANTIGRAVITY_OFFLINE", raising=False)
        recorder = _SubprocessRecorder([_FakeProcess(_std_events("ok"))])
        with patch("asyncio.create_subprocess_exec", new=recorder):
            provider = AntigravityProvider()
            await provider.execute(_agent(), {}, "prompt")
        assert not any(a.startswith("--add-dir=") for a in recorder.calls[0]["cmd"])
        assert "offline" not in provider.get_checkpoint_state()["antigravity"]

        monkeypatch.setenv("CONDUCTOR_ANTIGRAVITY_OFFLINE", "true")
        recorder = _SubprocessRecorder([_FakeProcess(_std_events("ok"))])
        with patch("asyncio.create_subprocess_exec", new=recorder):
            provider = AntigravityProvider()
            await provider.execute(_agent(tools=[]), {}, "prompt", tools=[])
        assert recorder.calls[0]["offline_hooks"] is None
        assert recorder.calls[0]["notools_md"] is not None

    async def test_deny_paths_env_denies_matching_tool_arguments(
        self, cli_stub: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("CONDUCTOR_ANTIGRAVITY_OFFLINE", raising=False)
        monkeypatch.setenv(
            "CONDUCTOR_ANTIGRAVITY_DENY_PATHS",
            json.dumps([r"(^|/)registered-docs(/|$)", r"\bgolden-branch\b"]),
        )
        recorder = _SubprocessRecorder([_FakeProcess(_std_events("ok"))])
        with patch("asyncio.create_subprocess_exec", new=recorder):
            provider = AntigravityProvider()
            await provider.execute(_agent(), {}, "prompt")

        call = recorder.calls[0]
        (group,) = call["offline_hooks"]["conductor-guard"]["PreToolUse"]
        assert group["matcher"] == ".*"
        assert provider.get_checkpoint_state()["antigravity"]["deny_paths"] == [
            r"(^|/)registered-docs(/|$)",
            r"\bgolden-branch\b",
        ]
        assert "offline" not in provider.get_checkpoint_state()["antigravity"]

        def decide(name: str, args: dict[str, Any]) -> dict[str, str]:
            payload = json.dumps({"toolCall": {"name": name, "args": args}})
            proc = subprocess.run(
                [sys.executable, "-I", str(call["offline_script"])],
                input=payload,
                capture_output=True,
                text=True,
                check=True,
            )
            return json.loads(proc.stdout)

        denied = decide("read_file", {"Path": "/x/specs/registered-docs/a.md"})
        assert denied["decision"] == "deny"
        assert "deny pattern 1" in denied["reason"]
        assert "registered-docs" not in denied["reason"]
        assert decide("list_dir", {"DirectoryPath": "specs/registered-docs"})["decision"] == "deny"
        assert (
            decide("run_command", {"CommandLine": "ls", "Cwd": "/x/registered-docs"})["decision"]
            == "deny"
        )
        assert (
            decide("run_command", {"CommandLine": "git show golden-branch:a.md"})["decision"]
            == "deny"
        )
        assert (
            decide("write_file", {"Path": "/out/a.md", "Content": "registered-docs"})["decision"]
            == "allow"
        )
        assert (
            decide("read_file", {"Path": "/x/specs/registered-docs-old/a.md"})["decision"]
            == "allow"
        )
        assert decide("search_web", {"query": "x"})["decision"] == "allow"

    async def test_allow_commands_exempt_only_exact_lines_from_network_check(
        self, cli_stub: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("CONDUCTOR_ANTIGRAVITY_OFFLINE", "1")
        monkeypatch.setenv("CONDUCTOR_ANTIGRAVITY_DENY_PATHS", json.dumps([r"secret-docs"]))
        follow = r"/run/py /run/tool\.py follow --origin '?https://docs\.example/[^\s']*'?"
        monkeypatch.setenv("CONDUCTOR_ANTIGRAVITY_ALLOW_COMMANDS", json.dumps([follow]))
        recorder = _SubprocessRecorder([_FakeProcess(_std_events("ok"))])
        with patch("asyncio.create_subprocess_exec", new=recorder):
            provider = AntigravityProvider()
            await provider.execute(_agent(), {}, "prompt")
        call = recorder.calls[0]
        assert provider.get_checkpoint_state()["antigravity"]["allow_commands"] == [follow]

        def decide(command: str) -> str:
            payload = json.dumps(
                {"toolCall": {"name": "run_command", "args": {"CommandLine": command}}}
            )
            proc = subprocess.run(
                [sys.executable, "-I", str(call["offline_script"])],
                input=payload,
                capture_output=True,
                text=True,
                check=True,
            )
            return json.loads(proc.stdout)["decision"]

        assert (
            decide("/run/py /run/tool.py follow --origin 'https://docs.example/a?b=1'") == "allow"
        )
        assert decide("/run/py /run/tool.py follow --origin https://docs.example/a") == "allow"
        assert decide("/run/py /run/tool.py follow --origin https://other.example/a") == "deny"
        assert (
            decide("/run/py /run/tool.py follow --origin https://docs.example/a; curl x") == "deny"
        )
        assert decide("/run/py /run/tool.py follow --origin https://docs.example/a && ls") == "deny"
        assert (
            decide("/run/py /run/tool.py follow --origin https://docs.example/a > /tmp/o") == "deny"
        )
        assert decide("/run/py /run/tool.py follow --origin 'https://docs.example/$(id)'") == "deny"
        assert decide("/run/py /run/tool.py follow --origin https://docs.example/`id`") == "deny"
        assert (
            decide("/run/py /run/tool.py follow --origin https://docs.example/secret-docs")
            == "deny"
        )
        assert decide("curl https://docs.example/a") == "deny"

    async def test_guard_log_records_each_checked_call_in_full(
        self, cli_stub: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        log = tmp_path / "guard.jsonl"
        monkeypatch.setenv("CONDUCTOR_ANTIGRAVITY_OFFLINE", "1")
        monkeypatch.setenv("CONDUCTOR_ANTIGRAVITY_DENY_PATHS", json.dumps(["a/secret", "b/secret"]))
        monkeypatch.setenv("CONDUCTOR_ANTIGRAVITY_GUARD_LOG", str(log))
        recorder = _SubprocessRecorder([_FakeProcess(_std_events("ok"))])
        with patch("asyncio.create_subprocess_exec", new=recorder):
            provider = AntigravityProvider()
            await provider.execute(_agent(), {}, "prompt")
        call = recorder.calls[0]
        assert provider.get_checkpoint_state()["antigravity"]["guard_log"] == str(log)

        long_path = "/x/" + "d" * 1500 + "/b/secret/f.md"
        for name, args in (
            ("read_file", {"Path": "/ok/f.md"}),
            ("read_file", {"Path": long_path}),
            ("search_web", {"query": "q"}),
            ("write_file", {"Path": "/ok/out.md", "Content": "a/secret"}),
        ):
            subprocess.run(
                [sys.executable, "-I", str(call["offline_script"])],
                input=json.dumps({"toolCall": {"name": name, "args": args}}),
                capture_output=True,
                text=True,
                check=True,
            )
        records = [json.loads(line) for line in log.read_text().splitlines()]
        assert [(r["tool"], r["decision"], r["kind"]) for r in records] == [
            ("read_file", "allow", ""),
            ("read_file", "deny", "deny-path:2"),
            ("search_web", "deny", "network"),
            ("write_file", "allow", ""),
        ]
        assert records[1]["values"] == [long_path]
        assert records[3]["values"] == ["/ok/out.md"]

        restored = AntigravityProvider(
            checkpoint_state=provider.get_checkpoint_state()["antigravity"]
        )
        assert restored.get_checkpoint_state()["antigravity"]["guard_log"] == str(log)

    async def test_deny_paths_env_rejects_invalid_values(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("CONDUCTOR_ANTIGRAVITY_DENY_PATHS", "not json")
        with pytest.raises(ProviderError, match="not valid JSON"):
            AntigravityProvider()
        monkeypatch.setenv("CONDUCTOR_ANTIGRAVITY_DENY_PATHS", json.dumps(["(unclosed"]))
        with pytest.raises(ProviderError, match="invalid regular expression"):
            AntigravityProvider()
        monkeypatch.setenv("CONDUCTOR_ANTIGRAVITY_DENY_PATHS", json.dumps("a"))
        with pytest.raises(ProviderError, match="JSON array"):
            AntigravityProvider()

    async def test_allow_commands_survive_checkpoint_resume_and_validate(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("CONDUCTOR_ANTIGRAVITY_ALLOW_COMMANDS", raising=False)
        restored = AntigravityProvider(
            checkpoint_state={"backend_settings": {"backend": "native"}, "allow_commands": ["a b"]}
        )
        assert restored.get_checkpoint_state()["antigravity"]["allow_commands"] == ["a b"]
        monkeypatch.setenv("CONDUCTOR_ANTIGRAVITY_ALLOW_COMMANDS", json.dumps(["(bad"]))
        with pytest.raises(ProviderError, match="invalid regular expression"):
            AntigravityProvider()

    async def test_deny_paths_survive_checkpoint_resume_without_env(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("CONDUCTOR_ANTIGRAVITY_DENY_PATHS", raising=False)
        restored = AntigravityProvider(
            checkpoint_state={"backend_settings": {"backend": "native"}, "deny_paths": ["a/b"]}
        )
        assert restored.get_checkpoint_state()["antigravity"]["deny_paths"] == ["a/b"]

    async def test_offline_survives_checkpoint_resume_without_env(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("CONDUCTOR_ANTIGRAVITY_OFFLINE", raising=False)
        restored = AntigravityProvider(
            checkpoint_state={"backend_settings": {"backend": "native"}, "offline": True}
        )
        assert restored.get_checkpoint_state()["antigravity"]["offline"] is True

    async def test_empty_tools_with_output_schema_retains_finish_tool(self, cli_stub: Path) -> None:
        recorder = _SubprocessRecorder(
            [_FakeProcess(_std_events('{"ans": "ok"}', structured_output={"ans": "ok"}))]
        )
        with patch("asyncio.create_subprocess_exec", new=recorder):
            provider = AntigravityProvider()
            agent = _agent(tools=[], output={"ans": OutputField(type="string")})
            output = await provider.execute(agent, {}, "prompt", tools=[])

        assert output.content == {"ans": "ok"}
        assert recorder.calls[0]["notools_md"] is not None
        assert "tools: [finish]" in recorder.calls[0]["notools_md"]

    async def test_nonempty_tool_allowlist_refused(self, cli_stub: Path) -> None:
        provider = AntigravityProvider()
        with pytest.raises(ProviderError, match="does not support per-agent workflow tool"):
            await provider.execute(_agent(tools=["search"]), {}, "prompt", tools=["search"])

    async def test_large_prompt_uses_stream_json_stdin(
        self, cli_stub: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(agy_mod, "_MAX_ARG_PROMPT_BYTES", 32)
        proc = _FakeProcess(_std_events("ok"))
        recorder = _SubprocessRecorder([proc])

        long_prompt = "Explain Antigravity subscription mode in detail please."
        with patch("asyncio.create_subprocess_exec", new=recorder):
            provider = AntigravityProvider()
            await provider.execute(_agent(), {}, long_prompt)

        cmd = recorder.calls[0]["cmd"]
        assert "--input-format" in cmd
        assert not any(a.startswith("--print=") for a in cmd)
        stdin_payload = json.loads(proc.stdin.buffer.decode("utf-8").strip())
        assert stdin_payload == {
            "type": "user",
            "message": {"role": "user", "content": long_prompt},
        }
        assert proc.stdin.closed is True


class TestStreamingEventsAndStructuredOutput:
    async def test_multi_step_tool_stream_emits_canonical_events_and_clean_json(
        self, cli_stub: Path
    ) -> None:
        stream_events: list[dict[str, Any] | str] = [
            {
                "event": "init",
                "conversation_id": "conv_tools",
                "init": {"model": "gemini-3.8-flash", "cwd": "/tmp"},
            },
            {
                "event": "step_update",
                "step_update": {
                    "conversation_id": "conv_tools",
                    "step_index": 1,
                    "state": "DONE",
                    "step_type": "agent_response",
                    "thinking": "Need to inspect config.yaml first.",
                    "text_delta": "Checking configuration...",
                },
            },
            {
                "event": "step_update",
                "step_update": {
                    "conversation_id": "conv_tools",
                    "step_index": 2,
                    "state": "ACTIVE",
                    "step_type": "tool",
                    "tool_name": "read_file",
                    "tool_info": {
                        "name": "read_file",
                        "parameters": {"Path": "config.yaml"},
                    },
                },
            },
            {
                "event": "step_update",
                "step_update": {
                    "conversation_id": "conv_tools",
                    "step_index": 2,
                    "state": "DONE",
                    "step_type": "tool",
                    "tool_name": "read_file",
                    "tool_info": {
                        "name": "read_file",
                        "parameters": {"Path": "config.yaml"},
                        "output": "port: 8080",
                    },
                },
            },
            {
                "event": "step_update",
                "step_update": {
                    "conversation_id": "conv_tools",
                    "step_index": 3,
                    "state": "DONE",
                    "step_type": "agent_response",
                    "text_delta": '{"port": 8080}',
                },
            },
            {
                "event": "result",
                "result": {
                    "conversation_id": "conv_tools",
                    "status": "SUCCESS",
                    "response": '{"port": 8080}',
                    "structured_output": {"port": 8080},
                    "usage": {"input_tokens": 200, "output_tokens": 40, "total_tokens": 240},
                },
            },
        ]
        recorder = _SubprocessRecorder([_FakeProcess(stream_events)])
        events: list[tuple[str, dict[str, Any]]] = []

        with patch("asyncio.create_subprocess_exec", new=recorder):
            provider = AntigravityProvider()
            agent = _agent(output={"port": OutputField(type="number")})
            output = await provider.execute(
                agent,
                {},
                "Find the configured port.",
                event_callback=lambda etype, data: events.append((etype, data)),
            )

        assert output.content == {"port": 8080}
        assert any(a.startswith("--json-schema=") for a in recorder.calls[0]["cmd"])
        assert [etype for etype, _ in events] == [
            "agent_turn_start",  # awaiting_model before subprocess
            "agent_turn_start",  # turn 1 starts
            "agent_reasoning",
            "agent_message",
            "agent_tool_start",
            "agent_tool_complete",
            "agent_turn_start",  # awaiting_model after tool completion
            "agent_turn_start",  # turn 2 starts
            "agent_message",
        ]
        assert events[0][1] == {"turn": "awaiting_model", "session_id": None}
        assert events[1][1] == {"turn": 1, "session_id": "conv_tools"}
        assert events[4][1] == {"tool_name": "read_file", "arguments": '{"Path": "config.yaml"}'}
        assert events[5][1] == {"tool_name": "read_file", "result": "port: 8080"}
        assert events[7][1] == {"turn": 2, "session_id": "conv_tools"}

    async def test_parse_recovery_resumes_same_conversation_and_sums_usage(
        self, cli_stub: Path
    ) -> None:
        recorder = _SubprocessRecorder(
            [
                _FakeProcess(
                    _std_events(
                        "Not valid JSON at all.",
                        conv_id="conv_rec",
                        input_tokens=100,
                        output_tokens=20,
                    )
                ),
                _FakeProcess(
                    _std_events(
                        '{"verdict": "ship"}',
                        conv_id="conv_rec",
                        structured_output={"verdict": "ship"},
                        input_tokens=50,
                        output_tokens=10,
                    )
                ),
            ]
        )
        events: list[tuple[str, dict[str, Any]]] = []

        with patch("asyncio.create_subprocess_exec", new=recorder):
            provider = AntigravityProvider()
            agent = _agent(output={"verdict": OutputField(type="string")})
            output = await provider.execute(
                agent,
                {},
                "Give verdict.",
                event_callback=lambda etype, data: events.append((etype, data)),
            )

        assert output.content == {"verdict": "ship"}
        assert len(recorder.calls) == 2
        assert "--conversation=conv_rec" in recorder.calls[1]["cmd"]
        assert output.input_tokens == 150
        assert output.output_tokens == 30
        assert output.tokens_used == 180
        recovery_events = [d for t, d in events if t == "agent_parse_recovery"]
        assert len(recovery_events) == 1
        assert recovery_events[0]["reason"] == "syntax"


class TestSessionResumeInterruptAndTimeout:
    async def test_session_resume_passes_conversation_flag_and_exports_only_active_ids(
        self, cli_stub: Path
    ) -> None:
        recorder = _SubprocessRecorder(
            [_FakeProcess(_std_events("resumed ok", conv_id="conv_prior"))]
        )
        with patch("asyncio.create_subprocess_exec", new=recorder):
            provider = AntigravityProvider()
            provider.set_resume_session_ids({"analyst": "conv_prior", "other": "conv_other"})
            output = await provider.execute(_agent(), {}, "Continue.")

        cmd = recorder.calls[0]["cmd"]
        assert "--conversation=conv_prior" in cmd
        # Tool-enabled conversations resume without a custom agent.
        assert not any(a.startswith("--agent=") for a in cmd)
        assert output.session_id == "conv_prior"
        assert provider.get_session_ids() == {"analyst": "conv_prior"}

    async def test_mid_stream_interrupt_terminates_process_and_returns_partial(
        self, cli_stub: Path
    ) -> None:
        interrupt = asyncio.Event()
        events: list[dict[str, Any] | str] = [
            {"event": "init", "conversation_id": "conv_int", "init": {}},
            {
                "event": "step_update",
                "step_update": {
                    "conversation_id": "conv_int",
                    "step_index": 1,
                    "state": "DONE",
                    "step_type": "agent_response",
                    "text_delta": "partial text",
                },
            },
            {
                "event": "step_update",
                "step_update": {
                    "conversation_id": "conv_int",
                    "step_index": 2,
                    "state": "DONE",
                    "step_type": "agent_response",
                    "text_delta": " should not arrive",
                },
            },
        ]
        proc = _FakeProcess(events, interrupt_after_line=(1, interrupt))
        recorder = _SubprocessRecorder([proc])

        with patch("asyncio.create_subprocess_exec", new=recorder):
            provider = AntigravityProvider()
            agent = _agent(output={"answer": OutputField(type="string")})
            output = await provider.execute(agent, {}, "Start.", interrupt_signal=interrupt)

        assert output.partial is True
        assert output.content == {"response": "partial text"}
        assert output.session_id == "conv_int"
        assert proc.terminated is True

    async def test_max_session_seconds_timeout_kills_process_and_records_session_id(
        self, cli_stub: Path
    ) -> None:
        events: list[dict[str, Any] | str] = [
            {"event": "init", "conversation_id": "conv_slow", "init": {}},
            {
                "event": "step_update",
                "step_update": {
                    "conversation_id": "conv_slow",
                    "step_index": 1,
                    "state": "DONE",
                    "step_type": "agent_response",
                    "text_delta": "too slow",
                },
            },
        ]
        proc = _FakeProcess(events, delay_per_line=0.05)
        recorder = _SubprocessRecorder([proc])

        with patch("asyncio.create_subprocess_exec", new=recorder):
            provider = AntigravityProvider(max_session_seconds=0.07)
            with pytest.raises(ProviderError, match="exceeded maximum session duration") as exc:
                await provider.execute(_agent(), {}, "Slow task.")

        assert exc.value.is_retryable is False
        assert proc.terminated is True
        assert provider.get_session_ids() == {"analyst": "conv_slow"}

    async def test_rate_limit_error_marked_retryable(self, cli_stub: Path) -> None:
        proc = _FakeProcess(
            [],
            returncode=1,
            stderr="Error: 429 RESOURCE_EXHAUSTED: subscription quota exceeded",
        )
        recorder = _SubprocessRecorder([proc])
        with patch("asyncio.create_subprocess_exec", new=recorder):
            provider = AntigravityProvider()
            with pytest.raises(ProviderError) as exc_info:
                await provider.execute(_agent(), {}, "Prompt.")

        assert exc_info.value.is_retryable is True


class TestLifecycleRegressions:
    @pytest.mark.parametrize(
        ("events", "returncode"),
        [
            ([], 0),
            ([{"event": "result", "result": None}], 0),
            ([{"event": "result", "result": {"status": "UNKNOWN"}}], 0),
            (_std_events(), 1),
        ],
    )
    async def test_incomplete_or_failed_process_is_not_success(
        self, cli_stub: Path, events: list[dict[str, Any]], returncode: int
    ) -> None:
        recorder = _SubprocessRecorder([_FakeProcess(events, returncode=returncode)])
        with patch("asyncio.create_subprocess_exec", new=recorder), pytest.raises(ProviderError):
            await AntigravityProvider().execute(_agent(), {}, "Prompt.")

    async def test_stderr_is_drained_while_stdout_is_active(self, cli_stub: Path) -> None:
        proc = _FakeProcess(_std_events(), stderr="x" * 100_000)
        original_readline = proc.stdout.readline
        drained = asyncio.Event()
        original_read = proc.stderr.read

        async def read_stderr(n: int = -1) -> bytes:
            chunk = await original_read(n)
            if not chunk:
                drained.set()
            return chunk

        async def read_stdout() -> bytes:
            await drained.wait()
            return await original_readline()

        with (
            patch.object(proc.stderr, "read", new=read_stderr),
            patch.object(proc.stdout, "readline", new=read_stdout),
            patch("asyncio.create_subprocess_exec", new=_SubprocessRecorder([proc])),
        ):
            output = await asyncio.wait_for(
                AntigravityProvider().execute(_agent(), {}, "Prompt."), timeout=2
            )
        assert output.content == {"response": "done"}

    async def test_stdin_backpressure_obeys_deadline(self, cli_stub: Path) -> None:
        proc = _FakeProcess(_std_events())

        async def blocked_drain() -> None:
            await asyncio.Event().wait()

        with (
            patch.object(proc.stdin, "drain", new=blocked_drain),
            patch("asyncio.create_subprocess_exec", new=_SubprocessRecorder([proc])),
            pytest.raises(ProviderError, match="maximum session duration"),
        ):
            await AntigravityProvider(max_session_seconds=0.05).execute(_agent(), {}, "x" * 70_000)
        assert proc.terminated

    async def test_recovery_interrupt_returns_partial(self, cli_stub: Path) -> None:
        interrupt = asyncio.Event()
        recovery = _FakeProcess(
            _std_events("partial recovery", conv_id="conv_rec"),
            interrupt_after_line=(2, interrupt),
        )
        recorder = _SubprocessRecorder(
            [_FakeProcess(_std_events("invalid JSON", conv_id="conv_rec")), recovery]
        )
        with patch("asyncio.create_subprocess_exec", new=recorder):
            output = await AntigravityProvider().execute(
                _agent(output={"answer": OutputField(type="string")}),
                {},
                "Prompt.",
                interrupt_signal=interrupt,
            )
        assert output.partial
        assert output.content == {"response": "partial recovery"}
        assert recovery.terminated
        assert len(recorder.calls) == 2

    async def test_relative_cli_path_is_resolved_before_spawn(
        self, cli_stub: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("ANTIGRAVITY_CLI_PATH", "./agy")
        workdir = tmp_path / "workspace"
        workdir.mkdir()
        recorder = _SubprocessRecorder([_FakeProcess(_std_events())])
        with patch("asyncio.create_subprocess_exec", new=recorder):
            await AntigravityProvider().execute(_agent(working_dir=str(workdir)), {}, "Prompt.")
        assert recorder.calls[0]["cmd"][0] == str(cli_stub.absolute())

    async def test_toolless_checkpoint_restarts_without_exporting_id(self, cli_stub: Path) -> None:
        provider = AntigravityProvider()
        provider.set_resume_session_ids({"analyst": "conv_old"})
        recorder = _SubprocessRecorder([_FakeProcess(_std_events(conv_id="conv_new"))])
        with patch("asyncio.create_subprocess_exec", new=recorder):
            output = await provider.execute(_agent(tools=[]), {}, "Continue.")
        cmd = recorder.calls[0]["cmd"]
        assert "--agent=conductor-notools" in cmd
        assert not any(arg.startswith("--conversation=") for arg in cmd)
        assert output.session_id is None
        assert provider.get_session_ids() == {}

    async def test_toolless_recovery_uses_fresh_isolated_agent(self, cli_stub: Path) -> None:
        recorder = _SubprocessRecorder(
            [
                _FakeProcess(_std_events("invalid JSON", conv_id="conv_old")),
                _FakeProcess(
                    _std_events(
                        '{"answer": "ok"}',
                        conv_id="conv_new",
                        structured_output={"answer": "ok"},
                    )
                ),
            ]
        )
        with patch("asyncio.create_subprocess_exec", new=recorder):
            output = await AntigravityProvider().execute(
                _agent(tools=[], output={"answer": OutputField(type="string")}),
                {},
                "Original task.",
            )
        assert output.content == {"answer": "ok"}
        assert output.session_id is None
        cmd = recorder.calls[1]["cmd"]
        assert "--agent=conductor-notools" in cmd
        assert not any(arg.startswith("--conversation=") for arg in cmd)
        assert "--dangerously-skip-permissions" not in cmd
        assert "inheritCustomizations: false" in recorder.calls[1]["notools_md"]
        assert any("Original task." in arg for arg in cmd)

    async def test_toolless_failure_does_not_export_session(self, cli_stub: Path) -> None:
        events = _std_events(conv_id="conv_failed")[:1]
        recorder = _SubprocessRecorder([_FakeProcess(events, returncode=1)])
        provider = AntigravityProvider()
        with patch("asyncio.create_subprocess_exec", new=recorder), pytest.raises(ProviderError):
            await provider.execute(_agent(tools=[]), {}, "Prompt.")
        assert provider.get_session_ids() == {}

    @pytest.mark.parametrize("error", [BrokenPipeError, ConnectionResetError])
    async def test_stdin_failure_preserves_cli_diagnostics(
        self, cli_stub: Path, error: type[Exception]
    ) -> None:
        proc = _FakeProcess([], returncode=1, stderr="429 rate limit exceeded")

        async def broken_drain() -> None:
            raise error()

        with (
            patch.object(proc.stdin, "drain", new=broken_drain),
            patch("asyncio.create_subprocess_exec", new=_SubprocessRecorder([proc])),
            pytest.raises(ProviderError, match="429 rate limit exceeded") as exc,
        ):
            await AntigravityProvider().execute(_agent(), {}, "x" * 70_000)
        assert exc.value.is_retryable
        assert proc.stdin.closed

    async def test_final_result_precedence_and_no_cumulative_duplicate(
        self, cli_stub: Path
    ) -> None:
        events = _std_events("authoritative")
        step = events[2]["step_update"]
        step["state"] = "ACTIVE"
        step["text_delta"] = "streamed"
        events.insert(
            3,
            {
                "event": "step_update",
                "step_update": {
                    "step_index": 1,
                    "step_type": "agent_response",
                    "state": "DONE",
                    "text": "streamed",
                },
            },
        )
        messages: list[str] = []

        def callback(kind: str, data: dict[str, Any]) -> None:
            if kind == "agent_message":
                messages.append(data["content"])

        recorder = _SubprocessRecorder([_FakeProcess(events)])
        with patch("asyncio.create_subprocess_exec", new=recorder):
            output = await AntigravityProvider().execute(
                _agent(), {}, "Prompt.", event_callback=callback
            )
        assert output.raw_response == "authoritative"
        assert messages == ["streamed"]

    @pytest.mark.parametrize("raw_text", ["", "Let me inspect the workspace first."])
    async def test_recovery_includes_invalid_structured_payload(
        self, cli_stub: Path, raw_text: str
    ) -> None:
        recorder = _SubprocessRecorder(
            [
                _FakeProcess(_std_events(raw_text, structured_output={"wrong": "value"})),
                _FakeProcess(_std_events("", structured_output={"answer": "ok"})),
            ]
        )
        with patch("asyncio.create_subprocess_exec", new=recorder):
            output = await AntigravityProvider().execute(
                _agent(output={"answer": OutputField(type="string")}), {}, "Prompt."
            )
        assert output.content == {"answer": "ok"}
        assert any('"wrong": "value"' in arg for arg in recorder.calls[1]["cmd"])

    async def test_parallel_tools_wait_for_all_completions(self, cli_stub: Path) -> None:
        events = _std_events()
        tools = [
            {
                "event": "step_update",
                "step_update": {
                    "step_index": index,
                    "step_type": "tool",
                    "state": state,
                    "tool_name": name,
                },
            }
            for index, state, name in [
                (3, "ACTIVE", "read"),
                (4, "ACTIVE", "search"),
                (3, "DONE", "read"),
                (4, "DONE", "search"),
            ]
        ]
        events[2:2] = tools
        emitted: list[tuple[str, dict[str, Any]]] = []
        recorder = _SubprocessRecorder([_FakeProcess(events)])
        with patch("asyncio.create_subprocess_exec", new=recorder):
            await AntigravityProvider().execute(
                _agent(),
                {},
                "Prompt.",
                event_callback=lambda kind, data: emitted.append((kind, data)),
            )
        awaiting = [
            i
            for i, (kind, data) in enumerate(emitted)
            if kind == "agent_turn_start" and data["turn"] == "awaiting_model"
        ]
        completed = [i for i, (kind, _) in enumerate(emitted) if kind == "agent_tool_complete"]
        assert len(awaiting) == 2
        assert awaiting[-1] > completed[-1]

    async def test_cli_discovery_preserves_symlink_and_rejects_nonexecutable(
        self, cli_stub: Path, tmp_path: Path
    ) -> None:
        link = tmp_path / "agy-link"
        link.symlink_to(cli_stub)
        assert find_agy_cli(link) == str(link)
        cli_stub.chmod(0o644)
        assert find_agy_cli(link) is None
