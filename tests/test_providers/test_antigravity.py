"""Unit tests for the AntigravityProvider implementation.

``google-antigravity`` is an optional extra, so every test here exercises the
provider against lightweight SDK doubles rather than skipping when the wheel is
absent — matching :mod:`tests.test_providers.test_codex`.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from pydantic import BaseModel

from conductor.config.schema import AgentDef, MCPServerDef, OutputField, ReasoningConfig
from conductor.exceptions import ProviderError, ValidationError
from conductor.executor.agent import AgentExecutor
from conductor.providers import antigravity as agy_mod
from conductor.providers.antigravity import AntigravityProvider


@dataclass
class Thought:
    text: str
    signature: str | None = None


@dataclass
class Text:
    text: str


@dataclass
class ToolCall:
    name: str
    args: dict[str, Any] = field(default_factory=dict)
    id: str | None = None
    server_name: str | None = None


@dataclass
class ToolResult:
    name: str = ""
    result: Any = None
    error: str | None = None
    id: str | None = None


@dataclass
class McpStdioServer:
    name: str
    command: str
    args: list[str] = field(default_factory=list)
    env: dict[str, str] | None = None


@dataclass
class McpStreamableHttpServer:
    name: str
    url: str
    headers: dict[str, str] | None = None


@dataclass
class GeminiModelOptions:
    thinking_level: str


@dataclass
class ModelTarget:
    name: str
    options: GeminiModelOptions


@dataclass
class CapabilitiesConfig:
    enabled_tools: list[Any] | None = None


@dataclass
class LocalAgentConfig:
    model: Any = None
    capabilities: Any = None
    save_dir: str | None = None
    system_instructions: str | None = None
    workspaces: list[str] | None = None
    policies: list[Any] | None = None
    mcp_servers: list[Any] | None = None
    skills_paths: list[str] | None = None
    conversation_id: str | None = None
    vertex: bool | None = None
    api_key: str | None = None
    project: str | None = None
    location: str | None = None


@dataclass
class _UsageMetadata:
    prompt_tokens: int = 120
    completion_tokens: int = 30
    total_tokens: int = 150
    cached_content_token_count: int = 20


class _FakePolicyNamespace:
    @staticmethod
    def allow_all() -> str:
        return "policy:allow_all"


class _FakeTypesNamespace:
    Thought = Thought
    Text = Text
    ToolCall = ToolCall
    ToolResult = ToolResult
    McpStdioServer = McpStdioServer
    McpStreamableHttpServer = McpStreamableHttpServer


class _ChatResponse:
    """Fake ``ChatResponse`` streaming semantic chunks."""

    def __init__(
        self,
        items: list[Any],
        *,
        structured: Any = None,
        usage: Any = None,
        delay_per_chunk: float = 0.0,
        interrupt_after_first: asyncio.Event | None = None,
    ) -> None:
        self._items = list(items)
        self._structured = structured
        self.usage = usage
        self._delay = delay_per_chunk
        self._interrupt_after_first = interrupt_after_first
        self.cancelled = False

    @property
    def chunks(self):
        async def _gen():
            for idx, item in enumerate(self._items):
                if self._delay:
                    await asyncio.sleep(self._delay)
                if idx == 0 and self._interrupt_after_first is not None:
                    self._interrupt_after_first.set()
                yield item

        return _gen()

    async def structured_output(self) -> Any:
        return self._structured

    async def cancel(self) -> None:
        self.cancelled = True


class _AgentRecorder:
    """Factory/recorder standing in for ``google.antigravity.Agent``."""

    def __init__(
        self,
        turns: list[_ChatResponse | Exception],
        *,
        conversation_id: str = "conv_001",
        initial_usage: _UsageMetadata | None = None,
        post_turn_usage: _UsageMetadata | None = None,
    ) -> None:
        self._turns = list(turns)
        self.conversation_id = conversation_id
        self.configs: list[LocalAgentConfig] = []
        self.prompts: list[str] = []
        self.responses: list[_ChatResponse] = []
        self._initial_usage = initial_usage
        self._post_turn_usage = post_turn_usage or _UsageMetadata()
        self.conversation = SimpleNamespace(
            id=conversation_id,
            total_usage=initial_usage,
        )

    def __call__(self, config: LocalAgentConfig) -> _AgentRecorder:
        self.configs.append(config)
        if config.conversation_id:
            self.conversation_id = config.conversation_id
            self.conversation.id = config.conversation_id
        return self

    async def __aenter__(self) -> _AgentRecorder:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None

    async def chat(self, prompt: str) -> _ChatResponse:
        self.prompts.append(prompt)
        nxt = self._turns.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        self.conversation.total_usage = self._post_turn_usage
        self.responses.append(nxt)
        return nxt


@pytest.fixture
def sdk_stub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Patch Antigravity SDK symbols and session save_dir."""
    monkeypatch.setenv("CONDUCTOR_ANTIGRAVITY_SAVE_DIR", str(tmp_path / "sessions"))
    with (
        patch.object(agy_mod, "ANTIGRAVITY_SDK_AVAILABLE", True),
        patch.object(agy_mod, "CapabilitiesConfig", CapabilitiesConfig),
        patch.object(agy_mod, "LocalAgentConfig", LocalAgentConfig),
        patch.object(agy_mod, "ModelTarget", ModelTarget),
        patch.object(agy_mod, "GeminiModelOptions", GeminiModelOptions),
        patch.object(agy_mod, "agy_types", _FakeTypesNamespace),
        patch.object(agy_mod, "agy_policy", _FakePolicyNamespace),
    ):
        yield


def _agent(**kwargs: Any) -> AgentDef:
    base: dict[str, Any] = {"name": "analyst", "prompt": "Inspect the module."}
    base.update(kwargs)
    return AgentDef(**base)


class TestAvailabilityAndValidation:
    def test_missing_sdk_raises_with_install_suggestion(self) -> None:
        with (
            patch.object(agy_mod, "ANTIGRAVITY_SDK_AVAILABLE", False),
            pytest.raises(ProviderError) as exc_info,
        ):
            AntigravityProvider()
        assert "google-antigravity" in str(exc_info.value)
        assert exc_info.value.suggestion is not None
        assert "google-antigravity" in exc_info.value.suggestion

    async def test_validate_connection_false_when_sdk_unavailable(self) -> None:
        provider = object.__new__(AntigravityProvider)
        with patch.object(agy_mod, "ANTIGRAVITY_SDK_AVAILABLE", False):
            assert await provider.validate_connection() is False

    async def test_validate_connection_honors_harness_env_var(
        self, sdk_stub: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        harness = tmp_path / "localharness"
        harness.write_text("#!/bin/sh\n")
        provider = AntigravityProvider()

        monkeypatch.setenv("ANTIGRAVITY_HARNESS_PATH", str(harness))
        assert await provider.validate_connection() is True

        monkeypatch.setenv("ANTIGRAVITY_HARNESS_PATH", str(tmp_path / "missing"))
        assert await provider.validate_connection() is False

    async def test_validate_connection_falls_back_to_path_lookup(
        self, sdk_stub: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("ANTIGRAVITY_HARNESS_PATH", raising=False)
        provider = AntigravityProvider()

        with patch(
            "shutil.which",
            side_effect=lambda name: "/usr/bin/agy" if name == "agy" else None,
        ):
            assert await provider.validate_connection() is True

        with patch("shutil.which", return_value=None):
            assert await provider.validate_connection() is False


class TestConfigurationAndCapabilities:
    async def test_working_dir_skills_system_prompt_and_auth_forwarded(
        self, sdk_stub: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        engine_dir = tmp_path / "engine"
        workspace_dir = tmp_path / "workspace"
        skills_dir = tmp_path / "skills"
        engine_dir.mkdir()
        workspace_dir.mkdir()
        skills_dir.mkdir()
        monkeypatch.chdir(engine_dir)

        recorder = _AgentRecorder([_ChatResponse([Text("done")])])
        with patch.object(agy_mod, "Agent", recorder):
            provider = AntigravityProvider(
                model="gemini-3.1-pro-preview",
                skill_directories=[str(skills_dir)],
                vertex=True,
                project="demo-proj",
                location="us-central1",
            )
            agent = _agent(
                working_dir="{{ workflow.input.ws }}",
                system_prompt="Focus on {{ workflow.input.focus }}.",
            )
            output = await AgentExecutor(provider).execute(
                agent,
                {"workflow": {"input": {"ws": "../workspace", "focus": "correctness"}}},
            )

        cfg = recorder.configs[0]
        assert cfg.model == "gemini-3.1-pro-preview"
        assert cfg.system_instructions == "Focus on correctness."
        assert cfg.workspaces is not None and len(cfg.workspaces) == 1
        assert Path(cfg.workspaces[0]).samefile(workspace_dir)
        assert cfg.skills_paths == [str(skills_dir)]
        assert cfg.vertex is True
        assert cfg.project == "demo-proj"
        assert cfg.location == "us-central1"
        assert cfg.policies == ["policy:allow_all"]
        assert output.content == {"response": "done"}
        assert output.model == "gemini-3.1-pro-preview"
        assert output.input_tokens == 120
        assert output.output_tokens == 30
        assert output.tokens_used == 150
        assert output.cache_read_tokens == 20
        assert output.session_id == "conv_001"

    @pytest.mark.parametrize(
        ("effort", "expected_thinking"),
        [
            ("low", "low"),
            ("medium", "medium"),
            ("high", "high"),
            ("xhigh", "extra_high"),
        ],
    )
    async def test_reasoning_effort_maps_to_model_target(
        self, sdk_stub: None, effort: str, expected_thinking: str
    ) -> None:
        recorder = _AgentRecorder([_ChatResponse([Text("ok")])])
        with patch.object(agy_mod, "Agent", recorder):
            provider = AntigravityProvider()
            agent = _agent(reasoning=ReasoningConfig(effort=effort))  # type: ignore[arg-type]
            await provider.execute(agent, {}, "prompt")

        model_spec = recorder.configs[0].model
        assert isinstance(model_spec, ModelTarget)
        assert model_spec.name == "gemini-3.8-flash"
        assert model_spec.options.thinking_level == expected_thinking

    async def test_mcp_servers_translated_from_dicts_and_models(
        self, sdk_stub: None
    ) -> None:
        recorder = _AgentRecorder([_ChatResponse([Text("ok")])])
        mcp_servers: dict[str, Any] = {
            "local_db": {
                "type": "stdio",
                "command": "python3",
                "args": ["-m", "db_mcp"],
                "env": {"DB_ENV": "test"},
            },
            "remote_api": MCPServerDef(
                type="http",
                url="http://127.0.0.1:8080/mcp",
                headers={"Authorization": "Bearer tok"},
            ),
        }
        with patch.object(agy_mod, "Agent", recorder):
            provider = AntigravityProvider(mcp_servers=mcp_servers)
            await provider.execute(_agent(), {}, "prompt")

        built = recorder.configs[0].mcp_servers
        assert built == [
            McpStdioServer(
                name="local_db",
                command="python3",
                args=["-m", "db_mcp"],
                env={"DB_ENV": "test"},
            ),
            McpStreamableHttpServer(
                name="remote_api",
                url="http://127.0.0.1:8080/mcp",
                headers={"Authorization": "Bearer tok"},
            ),
        ]

    async def test_sse_mcp_server_refused_with_clear_error(self, sdk_stub: None) -> None:
        provider = AntigravityProvider(
            mcp_servers={"legacy": {"type": "sse", "url": "http://localhost:9000/sse"}}
        )
        with pytest.raises(ProviderError, match="does not support"):
            await provider.execute(_agent(), {}, "prompt")

    async def test_empty_tools_disables_all_tools_and_mcp(self, sdk_stub: None) -> None:
        recorder = _AgentRecorder([_ChatResponse([Text("pure text")])])
        with patch.object(agy_mod, "Agent", recorder):
            provider = AntigravityProvider(
                mcp_servers={"local_db": {"type": "stdio", "command": "python3"}}
            )
            await provider.execute(_agent(tools=[]), {}, "prompt", tools=[])

        cfg = recorder.configs[0]
        assert cfg.capabilities == CapabilitiesConfig(enabled_tools=[])
        assert cfg.policies is None
        assert cfg.mcp_servers is None

    async def test_nonempty_tool_allowlist_refused(self, sdk_stub: None) -> None:
        provider = AntigravityProvider()
        with pytest.raises(ProviderError, match="does not support per-agent workflow tool"):
            await provider.execute(_agent(tools=["search"]), {}, "prompt", tools=["search"])


class TestStreamingEventsAndStructuredOutput:
    async def test_multi_step_tool_stream_emits_canonical_events_and_clean_json(
        self, sdk_stub: None
    ) -> None:
        chunks = [
            Thought("Need to inspect config.yaml first."),
            Text("Checking configuration..."),
            ToolCall(name="view_file", args={"path": "config.yaml"}, id="call_1"),
            ToolResult(id="call_1", result="port: 8080"),
            Thought("Found the port."),
            Text('{"port": 8080}'),
        ]
        recorder = _AgentRecorder([_ChatResponse(chunks)])
        events: list[tuple[str, dict[str, Any]]] = []

        with patch.object(agy_mod, "Agent", recorder):
            provider = AntigravityProvider()
            agent = _agent(output={"port": OutputField(type="number")})
            output = await provider.execute(
                agent,
                {},
                "Find the configured port.",
                event_callback=lambda etype, data: events.append((etype, data)),
            )

        # Pre-tool chatter ("Checking configuration...") must not break final JSON parsing.
        assert output.content == {"port": 8080}
        assert [etype for etype, _ in events] == [
            "agent_turn_start",  # awaiting_model before chat()
            "agent_turn_start",  # turn 1 starts
            "agent_reasoning",
            "agent_message",
            "agent_tool_start",
            "agent_tool_complete",
            "agent_turn_start",  # awaiting_model after tool result
            "agent_turn_start",  # turn 2 starts
            "agent_reasoning",
            "agent_message",
        ]
        assert events[0][1] == {"turn": "awaiting_model", "session_id": "conv_001"}
        assert events[1][1] == {"turn": 1, "session_id": "conv_001"}
        assert events[4][1] == {"tool_name": "view_file", "arguments": '{"path": "config.yaml"}'}
        assert events[5][1] == {"tool_name": "view_file", "result": "port: 8080"}
        assert events[7][1] == {"turn": 2, "session_id": "conv_001"}

    async def test_parse_recovery_retries_in_same_session_and_succeeds(
        self, sdk_stub: None
    ) -> None:
        recorder = _AgentRecorder(
            [
                _ChatResponse([Text("Not valid JSON at all.")]),
                _ChatResponse([Text('{"verdict": "ship"}')]),
            ]
        )
        events: list[tuple[str, dict[str, Any]]] = []

        with patch.object(agy_mod, "Agent", recorder):
            provider = AntigravityProvider()
            agent = _agent(output={"verdict": OutputField(type="string")})
            output = await provider.execute(
                agent,
                {},
                "Give verdict.",
                event_callback=lambda etype, data: events.append((etype, data)),
            )

        assert output.content == {"verdict": "ship"}
        assert len(recorder.configs) == 1  # Re-prompted inside the same Agent session!
        assert len(recorder.prompts) == 2
        recovery_events = [d for t, d in events if t == "agent_parse_recovery"]
        assert len(recovery_events) == 1
        assert recovery_events[0]["reason"] == "syntax"

    async def test_structured_output_pydantic_fast_path(self, sdk_stub: None) -> None:
        class _Summary(BaseModel):
            summary: str

        recorder = _AgentRecorder(
            [_ChatResponse([Text("prose")], structured=_Summary(summary="clean"))]
        )
        with patch.object(agy_mod, "Agent", recorder):
            provider = AntigravityProvider()
            agent = _agent(output={"summary": OutputField(type="string")})
            output = await provider.execute(agent, {}, "Summarize.")

        assert output.content == {"summary": "clean"}


class TestSessionResumeInterruptAndTimeout:
    async def test_session_resume_passes_conversation_id_and_computes_usage_delta(
        self, sdk_stub: None
    ) -> None:
        prior = _UsageMetadata(
            prompt_tokens=100,
            completion_tokens=40,
            total_tokens=140,
            cached_content_token_count=10,
        )
        after = _UsageMetadata(
            prompt_tokens=160,
            completion_tokens=55,
            total_tokens=215,
            cached_content_token_count=25,
        )
        recorder = _AgentRecorder(
            [_ChatResponse([Text("resumed ok")])],
            conversation_id="conv_prior",
            initial_usage=prior,
            post_turn_usage=after,
        )
        with patch.object(agy_mod, "Agent", recorder):
            provider = AntigravityProvider()
            provider.set_resume_session_ids({"analyst": "conv_prior", "other": "conv_other"})
            output = await provider.execute(_agent(), {}, "Continue.")

        assert recorder.configs[0].conversation_id == "conv_prior"
        assert output.session_id == "conv_prior"
        assert output.input_tokens == 60
        assert output.output_tokens == 15
        assert output.tokens_used == 75
        assert output.cache_read_tokens == 15
        assert provider.get_session_ids() == {
            "analyst": "conv_prior",
            "other": "conv_other",
        }

    async def test_mid_stream_interrupt_returns_partial_output_and_cancels(
        self, sdk_stub: None
    ) -> None:
        interrupt = asyncio.Event()
        response = _ChatResponse(
            [Text("partial text"), Text(" should not arrive")],
            interrupt_after_first=interrupt,
        )
        recorder = _AgentRecorder([response], conversation_id="conv_int")
        with patch.object(agy_mod, "Agent", recorder):
            provider = AntigravityProvider()
            agent = _agent(output={"answer": OutputField(type="string")})
            output = await provider.execute(
                agent, {}, "Start.", interrupt_signal=interrupt
            )

        assert output.partial is True
        assert output.content == {"response": "partial text"}
        assert output.session_id == "conv_int"
        assert response.cancelled is True

    async def test_max_session_seconds_timeout_cancels_and_records_session_id(
        self, sdk_stub: None
    ) -> None:
        response = _ChatResponse([Text("slow")], delay_per_chunk=0.2)
        recorder = _AgentRecorder([response], conversation_id="conv_slow")
        with patch.object(agy_mod, "Agent", recorder):
            provider = AntigravityProvider(max_session_seconds=0.03)
            with pytest.raises(ProviderError, match="exceeded maximum session duration") as exc:
                await provider.execute(_agent(), {}, "Slow task.")

        assert exc.value.is_retryable is False
        assert response.cancelled is True
        assert provider.get_session_ids() == {"analyst": "conv_slow"}

    async def test_rate_limit_error_marked_retryable(self, sdk_stub: None) -> None:
        recorder = _AgentRecorder([RuntimeError("429 RESOURCE_EXHAUSTED: quota exceeded")])
        with patch.object(agy_mod, "Agent", recorder):
            provider = AntigravityProvider()
            with pytest.raises(ProviderError) as exc_info:
                await provider.execute(_agent(), {}, "Prompt.")

        assert exc_info.value.is_retryable is True
