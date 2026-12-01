"""Unit tests for Antigravity CTH backend routing, gateway readiness, and checkpoints."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from conductor.config.schema import (
    AgentDef,
    OutputField,
    ReasoningConfig,
    RuntimeConfig,
    WorkflowConfig,
    WorkflowDef,
)
from conductor.exceptions import ProviderError, ValidationError
from conductor.providers import antigravity as agy_mod
from conductor.providers import antigravity_backend as backend_mod
from conductor.providers.antigravity import AntigravityProvider
from conductor.providers.antigravity_backend import (
    CTH_DEFAULT_MODEL,
    CTH_MODELS,
    backend_environment,
    backend_settings,
    ensure_cth_service_ready,
    resolve_backend,
    split_model_effort_suffix,
)
from conductor.providers.factory import create_provider
from conductor.providers.registry import ProviderRegistry

from .test_antigravity import _agent, _FakeProcess, _std_events, _SubprocessRecorder


class _EnvRecordingSubprocessRecorder(_SubprocessRecorder):
    """Extends ``_SubprocessRecorder`` to capture the ``env`` passed to each spawn."""

    async def __call__(self, *cmd: str, **kwargs: Any) -> _FakeProcess:
        proc = await super().__call__(*cmd, **kwargs)
        self.calls[-1]["env"] = kwargs.get("env")
        return proc


@pytest.fixture
def isolated_cth_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolate CTH env vars and state dir from any real host CTH service."""
    state_home = tmp_path / "xdg-state"
    state_home.mkdir()
    monkeypatch.setenv("XDG_STATE_HOME", str(state_home))

    for var in (
        "CONDUCTOR_ANTIGRAVITY_BACKEND",
        "AGENT_PROVIDERS_ROOT",
        "CTH_SERVICE_PORT",
        "CTH_SERVICE_KEY",
        "CTH_SERVICE_KEY_FILE",
        "CTH_SERVICE_PID_FILE",
        "CTH_SERVICE_START_TIMEOUT",
        "CTH_AGY_MODELS",
        "CTH_AGY_MODEL",
    ):
        monkeypatch.delenv(var, raising=False)

    fake_agy = tmp_path / "agy"
    fake_agy.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_agy.chmod(0o755)
    monkeypatch.setenv("ANTIGRAVITY_CLI_PATH", str(fake_agy))

    key_dir = state_home / "agent-providers" / "cth"
    key_dir.mkdir(parents=True)
    key_file = key_dir / "service-key"
    key_file.write_text("sk-cth-state-key\n", encoding="utf-8")
    return tmp_path


class TestBackendResolutionAndSettings:
    def test_native_is_default_and_unknown_backend_fails(
        self, isolated_cth_env: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert resolve_backend() == "native"
        assert backend_settings("native") == {"backend": "native"}
        assert AntigravityProvider()._backend == "native"
        assert AntigravityProvider()._default_model == "gemini-3.8-flash"

        monkeypatch.setenv("CONDUCTOR_ANTIGRAVITY_BACKEND", "   ")
        assert resolve_backend() == "native"

        with pytest.raises(ProviderError, match="Unknown Antigravity backend"):
            AntigravityProvider(backend="cth-deepseek")

    def test_cth_settings_defaults_and_secret_hygiene(
        self, isolated_cth_env: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("CONDUCTOR_ANTIGRAVITY_BACKEND", "cth")
        monkeypatch.setenv("CTH_SERVICE_KEY", "sk-super-secret-value")

        settings = backend_settings("cth")
        assert settings["backend"] == "cth"
        assert settings["port"] == "4100"
        assert settings["gateway_url"] == "http://127.0.0.1:4100"
        assert settings["wire_protocol"] == "openai"
        assert settings["models"] == ",".join(CTH_MODELS)
        assert settings["key_file"] == str(
            (isolated_cth_env / "xdg-state" / "agent-providers" / "cth" / "service-key").resolve()
        )
        # Credentials must never leak into public settings or checkpoint state.
        assert "sk-super-secret-value" not in json.dumps(settings)
        assert "sk-cth-state-key" not in json.dumps(settings)

        provider = AntigravityProvider()
        assert provider._backend == "cth"
        assert provider._default_model == CTH_DEFAULT_MODEL
        cp_state = provider.get_checkpoint_state()
        assert "sk-super-secret-value" not in json.dumps(cp_state)
        assert "sk-cth-state-key" not in json.dumps(cp_state)

    def test_cth_respects_custom_port_models_and_model_env(
        self, isolated_cth_env: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("CTH_SERVICE_PORT", "4199")
        monkeypatch.setenv("CTH_AGY_MODELS", "gemini-4-argon-high,gemini-3.8-flash-low")
        monkeypatch.setenv("CTH_AGY_MODEL", "gemini-3.8-flash")

        settings = backend_settings("cth")
        assert settings["port"] == "4199"
        assert settings["gateway_url"] == "http://127.0.0.1:4199"
        assert settings["models"] == "gemini-4-argon-high,gemini-3.8-flash-low"

        provider = AntigravityProvider(backend="cth")
        assert provider._default_model == "gemini-3.8-flash"

    @pytest.mark.parametrize("port", ["no", "-1", "0", "65536", "4100/v1", "１２"])
    def test_bad_port_fails_closed(
        self, isolated_cth_env: Path, monkeypatch: pytest.MonkeyPatch, port: str
    ) -> None:
        monkeypatch.setenv("CTH_SERVICE_PORT", port)
        with pytest.raises(ProviderError, match="CTH_SERVICE_PORT"):
            backend_settings("cth")

    def test_discovers_live_pid_record_port_and_key_file(
        self, isolated_cth_env: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        custom_key = isolated_cth_env / "custom-key"
        custom_key.write_text("sk-from-pid-record\n", encoding="utf-8")
        pid_file = isolated_cth_env / "cth.pid"
        my_pid = os.getpid()
        start_time = backend_mod._process_start_time(my_pid)
        assert start_time is not None
        pid_file.write_text(
            json.dumps(
                {
                    "pid": my_pid,
                    "start_time": start_time,
                    "port": 4215,
                    "ready": True,
                    "key_file": str(custom_key),
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setenv("CTH_SERVICE_PID_FILE", str(pid_file))

        settings = backend_settings("cth")
        assert settings["port"] == "4215"
        assert settings["gateway_url"] == "http://127.0.0.1:4215"
        assert settings["key_file"] == str(custom_key.resolve())
        env = backend_environment(settings)
        assert env["AGY_LLM_GATEWAY_API_KEY"] == "sk-from-pid-record"

        # Stale PID record with mismatched start_time is ignored.
        pid_file.write_text(
            json.dumps(
                {
                    "pid": my_pid,
                    "start_time": start_time + 999,
                    "port": 4299,
                    "ready": True,
                    "key_file": str(custom_key),
                }
            ),
            encoding="utf-8",
        )
        stale_settings = backend_settings("cth")
        assert stale_settings["port"] == "4100"

    def test_legacy_agent_providers_key_file_fallback(
        self, isolated_cth_env: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Remove the XDG state key so AGENT_PROVIDERS_ROOT/.cth-service-key is used.
        (isolated_cth_env / "xdg-state" / "agent-providers" / "cth" / "service-key").unlink()
        root = isolated_cth_env / "agent-providers"
        root.mkdir()
        legacy_key = root / ".cth-service-key"
        legacy_key.write_text("sk-legacy-key\n", encoding="utf-8")
        monkeypatch.setenv("AGENT_PROVIDERS_ROOT", str(root))

        settings = backend_settings("cth")
        assert settings["key_file"] == str(legacy_key.resolve())
        assert backend_environment(settings)["AGY_LLM_GATEWAY_API_KEY"] == "sk-legacy-key"

    def test_backend_environment_strips_stale_gateway_vars(
        self, isolated_cth_env: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("AGY_LLM_GATEWAY_HEADERS", "X-Old: 1")
        monkeypatch.setenv("AGY_LLM_GATEWAY_CA_CERT", "/old/ca.pem")
        monkeypatch.setenv("AGY_LLM_GATEWAY_URL", "https://other.invalid")

        settings = backend_settings("cth")
        env = backend_environment(settings)
        assert "AGY_LLM_GATEWAY_HEADERS" not in env
        assert "AGY_LLM_GATEWAY_CA_CERT" not in env
        assert env["AGY_LLM_GATEWAY_URL"] == "http://127.0.0.1:4100"
        assert env["AGY_LLM_GATEWAY_API_KEY"] == "sk-cth-state-key"
        assert env["AGY_LLM_GATEWAY_WIRE_PROTOCOL"] == "openai"
        assert env["AGY_LLM_GATEWAY_MODELS"] == ",".join(CTH_MODELS)

        # Explicit CTH_SERVICE_KEY takes precedence over key file.
        monkeypatch.setenv("CTH_SERVICE_KEY", "sk-explicit-env")
        assert backend_environment(settings)["AGY_LLM_GATEWAY_API_KEY"] == "sk-explicit-env"

    def test_missing_or_empty_key_raises_clear_error(
        self, isolated_cth_env: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        key_file = isolated_cth_env / "xdg-state" / "agent-providers" / "cth" / "service-key"
        key_file.write_text("   \n", encoding="utf-8")
        settings = backend_settings("cth")
        with pytest.raises(ProviderError, match="empty"):
            backend_environment(settings)

        key_file.unlink()
        settings_no_key = backend_settings("cth")
        assert settings_no_key["key_file"] is None
        with pytest.raises(ProviderError, match="CTH_SERVICE_KEY"):
            backend_environment(settings_no_key)

    def test_split_model_effort_suffix(self) -> None:
        assert split_model_effort_suffix("gemini-4-argon-high") == ("gemini-4-argon", "high")
        assert split_model_effort_suffix("gemini-4-argon-xhigh") == ("gemini-4-argon", "xhigh")
        assert split_model_effort_suffix("gemini-4-argon") == ("gemini-4-argon", None)
        assert split_model_effort_suffix("-high") == ("-high", None)


class TestCthExecutionAndEffort:
    async def test_cth_execute_injects_gateway_env_and_default_high_effort(
        self, isolated_cth_env: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("AGY_LLM_GATEWAY_CUSTOM_HEADER", "should-be-stripped")
        recorder = _EnvRecordingSubprocessRecorder(
            [_FakeProcess(_std_events("cth ok", model="gemini-4-argon"))]
        )
        provider = AntigravityProvider(backend="cth")

        with patch.object(asyncio, "create_subprocess_exec", new=recorder):
            out = await provider.execute(_agent(), {}, "Summarize status.")

        assert out.content == {"response": "cth ok"}
        assert out.model == "gemini-4-argon"
        call = recorder.calls[0]
        assert "--model=gemini-4-argon" in call["cmd"]
        assert "--effort=high" in call["cmd"]
        assert "--dangerously-skip-permissions" in call["cmd"]
        env = call["env"]
        assert env is not None
        assert env["AGY_LLM_GATEWAY_URL"] == "http://127.0.0.1:4100"
        assert env["AGY_LLM_GATEWAY_API_KEY"] == "sk-cth-state-key"
        assert env["AGY_LLM_GATEWAY_WIRE_PROTOCOL"] == "openai"
        assert env["AGY_LLM_GATEWAY_MODELS"] == ",".join(CTH_MODELS)
        assert "AGY_LLM_GATEWAY_CUSTOM_HEADER" not in env

    async def test_native_execute_inherits_env(self, isolated_cth_env: Path) -> None:
        recorder = _EnvRecordingSubprocessRecorder([_FakeProcess(_std_events("native ok"))])
        provider = AntigravityProvider(backend="native")

        with patch.object(asyncio, "create_subprocess_exec", new=recorder):
            out = await provider.execute(_agent(), {}, "Hi")

        assert out.content == {"response": "native ok"}
        assert recorder.calls[0]["env"] is None
        assert not any(arg.startswith("--effort=") for arg in recorder.calls[0]["cmd"])

    async def test_cth_parse_recovery_preserves_gateway_env(self, isolated_cth_env: Path) -> None:
        recorder = _EnvRecordingSubprocessRecorder(
            [
                _FakeProcess(_std_events("not json", model="gemini-4-argon")),
                _FakeProcess(
                    _std_events(
                        '{"status": "ok"}',
                        model="gemini-4-argon",
                        structured_output={"status": "ok"},
                    )
                ),
            ]
        )
        provider = AntigravityProvider(backend="cth")
        agent = _agent(output={"status": OutputField(type="string")})

        with patch.object(asyncio, "create_subprocess_exec", new=recorder):
            out = await provider.execute(agent, {}, "Return status.")

        assert out.content == {"status": "ok"}
        assert len(recorder.calls) == 2
        for call in recorder.calls:
            assert call["env"]["AGY_LLM_GATEWAY_URL"] == "http://127.0.0.1:4100"
            assert call["env"]["AGY_LLM_GATEWAY_API_KEY"] == "sk-cth-state-key"

    async def test_cth_rejects_xhigh_effort(self, isolated_cth_env: Path) -> None:
        provider = AntigravityProvider(backend="cth")
        with pytest.raises(ValidationError, match="CTH Gemini backend does not support"):
            await provider.execute(
                _agent(reasoning=ReasoningConfig(effort="xhigh")),
                {},
                "Think deeply.",
            )

        provider_default_xhigh = AntigravityProvider(
            backend="cth", default_reasoning_effort="xhigh"
        )
        with pytest.raises(ValidationError, match="CTH Gemini backend does not support"):
            await provider_default_xhigh.execute(_agent(), {}, "Think deeply.")

        with pytest.raises(ValidationError, match="CTH Gemini backend does not support"):
            await provider.execute(_agent(model="gemini-4-argon-xhigh"), {}, "Think deeply.")

    async def test_suffixed_model_omits_effort_flag_and_catches_explicit_conflicts(
        self, isolated_cth_env: Path
    ) -> None:
        recorder = _EnvRecordingSubprocessRecorder(
            [
                _FakeProcess(_std_events("one", model="gemini-4-argon-low")),
                _FakeProcess(_std_events("two", model="gemini-3.8-flash-medium")),
            ]
        )
        provider = AntigravityProvider(backend="cth", default_reasoning_effort="high")

        with patch.object(asyncio, "create_subprocess_exec", new=recorder):
            await provider.execute(_agent(model="gemini-4-argon-low"), {}, "Prompt 1")
            await provider.execute(
                _agent(
                    model="gemini-3.8-flash-medium",
                    reasoning=ReasoningConfig(effort="medium"),
                ),
                {},
                "Prompt 2",
            )

        assert "--model=gemini-4-argon-low" in recorder.calls[0]["cmd"]
        assert not any(arg.startswith("--effort=") for arg in recorder.calls[0]["cmd"])
        assert "--model=gemini-3.8-flash-medium" in recorder.calls[1]["cmd"]
        assert not any(arg.startswith("--effort=") for arg in recorder.calls[1]["cmd"])

        with pytest.raises(ValidationError, match="conflicts with reasoning.effort='high'"):
            await provider.execute(
                _agent(
                    model="gemini-4-argon-low",
                    reasoning=ReasoningConfig(effort="high"),
                ),
                {},
                "Prompt 3",
            )


class TestCthGatewayValidationAndAutoStart:
    async def test_validate_connection_succeeds_when_gateway_healthy(
        self, isolated_cth_env: Path
    ) -> None:
        provider = AntigravityProvider(backend="cth")
        with patch.object(backend_mod, "_probe_loopback", return_value=200) as mock_probe:
            assert await provider.validate_connection() is True
            # Second call is cached and does not re-probe.
            assert await provider.validate_connection() is True
        mock_probe.assert_called_once_with(4100, "/health/ready", key="sk-cth-state-key")

    async def test_validate_connection_rejects_invalid_key_without_autostart(
        self, isolated_cth_env: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("AGENT_PROVIDERS_ROOT", str(isolated_cth_env))
        provider = AntigravityProvider(backend="cth")
        with (
            patch.object(backend_mod, "_probe_loopback", return_value=401),
            patch.object(backend_mod, "_auto_start_cth_service") as mock_start,
            pytest.raises(ProviderError, match="rejected the service key"),
        ):
            await provider.validate_connection()
        mock_start.assert_not_called()

    async def test_validate_connection_falls_back_to_legacy_health_endpoint(
        self, isolated_cth_env: Path
    ) -> None:
        provider = AntigravityProvider(backend="cth")
        with patch.object(backend_mod, "_probe_loopback", side_effect=[404, 200]) as mock_probe:
            assert await provider.validate_connection() is True
        assert mock_probe.call_count == 2

    async def test_validate_connection_fails_clearly_when_unreachable_and_no_root(
        self, isolated_cth_env: Path
    ) -> None:
        provider = AntigravityProvider(backend="cth")
        with (
            patch.object(backend_mod, "_probe_loopback", return_value=None),
            pytest.raises(ProviderError, match="not reachable at http://127.0.0.1:4100") as exc,
        ):
            await provider.validate_connection()
        assert exc.value.suggestion is not None
        assert "AGENT_PROVIDERS_ROOT" in exc.value.suggestion

    async def test_validate_connection_autostarts_service_via_agent_providers_root(
        self, isolated_cth_env: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = isolated_cth_env / "agent-providers"
        root.mkdir()
        (root / "launch.py").write_text("# stub\n", encoding="utf-8")
        started_key = isolated_cth_env / "started-key"
        started_key.write_text("sk-started-key\n", encoding="utf-8")
        monkeypatch.setenv("AGENT_PROVIDERS_ROOT", str(root))

        provider = AntigravityProvider(backend="cth")
        probe_results = [None, 200]
        with (
            patch.object(backend_mod, "_probe_loopback", side_effect=probe_results),
            patch.object(
                backend_mod,
                "_auto_start_cth_service",
                return_value={"port": 4150, "key_file": str(started_key)},
            ) as mock_start,
        ):
            assert await provider.validate_connection() is True

        mock_start.assert_called_once()
        assert provider._backend_settings["port"] == "4150"
        assert provider._backend_settings["gateway_url"] == "http://127.0.0.1:4150"
        assert provider._backend_settings["key_file"] == str(started_key.resolve())

    def test_ensure_cth_service_ready_rejects_bad_agent_providers_root(
        self, isolated_cth_env: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bad_root = isolated_cth_env / "not-agent-providers"
        bad_root.mkdir()
        monkeypatch.setenv("AGENT_PROVIDERS_ROOT", str(bad_root))
        settings = backend_settings("cth")
        with (
            patch.object(backend_mod, "_probe_loopback", return_value=None),
            pytest.raises(ProviderError, match="does not contain launch.py"),
        ):
            ensure_cth_service_ready(settings)

    async def test_validate_connection_returns_false_when_agy_missing(
        self, isolated_cth_env: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ANTIGRAVITY_CLI_PATH", "/nonexistent/agy")
        provider = AntigravityProvider(backend="cth")
        with patch.object(backend_mod, "_probe_loopback") as mock_probe:
            assert await provider.validate_connection() is False
        mock_probe.assert_not_called()


class TestCthCheckpointAndRegistry:
    def test_checkpoint_state_round_trips_and_rejects_conflict(
        self, isolated_cth_env: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("CTH_SERVICE_PORT", "4188")
        provider = AntigravityProvider(backend="cth")
        saved = provider.get_checkpoint_state()["antigravity"]

        # Resuming in a clean shell without CONDUCTOR_ANTIGRAVITY_BACKEND stays on CTH.
        monkeypatch.delenv("CONDUCTOR_ANTIGRAVITY_BACKEND", raising=False)
        monkeypatch.setenv("CTH_SERVICE_PORT", "4999")
        restored = AntigravityProvider(checkpoint_state=saved)
        assert restored._backend == "cth"
        assert restored._backend_settings["port"] == "4188"
        assert restored._backend_settings["gateway_url"] == "http://127.0.0.1:4188"
        assert restored.get_checkpoint_state() == {"antigravity": saved}

        with pytest.raises(ProviderError, match="conflicts with the checkpoint"):
            AntigravityProvider(backend="native", checkpoint_state=saved)

        with pytest.raises(ProviderError, match="missing public backend settings"):
            AntigravityProvider(checkpoint_state={})

        with pytest.raises(ProviderError, match="Invalid saved native Antigravity"):
            AntigravityProvider(
                checkpoint_state={"backend_settings": {"backend": "native", "extra": 1}}
            )

    async def test_factory_and_registry_persist_and_restore_cth_checkpoint_state(
        self, isolated_cth_env: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("CONDUCTOR_ANTIGRAVITY_BACKEND", "cth")
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="cth-test",
                entry_point="worker",
                runtime=RuntimeConfig(provider="antigravity"),
            ),
            agents=[AgentDef(name="worker", prompt="Hello")],
        )

        with patch.object(backend_mod, "_probe_loopback", return_value=200):
            async with ProviderRegistry(config) as registry:
                provider = await registry.get_provider(config.agents[0])
                assert isinstance(provider, AntigravityProvider)
                assert provider._backend == "cth"
                saved_state = registry.get_checkpoint_state()

        assert saved_state["antigravity"]["backend_settings"]["backend"] == "cth"
        assert "sk-cth-state-key" not in json.dumps(saved_state)

        # Resume in a fresh native shell: restored checkpoint state wins.
        monkeypatch.delenv("CONDUCTOR_ANTIGRAVITY_BACKEND", raising=False)
        with patch.object(backend_mod, "_probe_loopback", return_value=200):
            async with ProviderRegistry(config) as resumed_registry:
                resumed_registry.set_checkpoint_state(saved_state)
                resumed_provider = await resumed_registry.get_provider(config.agents[0])
                assert isinstance(resumed_provider, AntigravityProvider)
                assert resumed_provider._backend == "cth"

    async def test_factory_forwards_checkpoint_state(self, isolated_cth_env: Path) -> None:
        saved = AntigravityProvider(backend="cth").get_checkpoint_state()["antigravity"]
        provider = await create_provider(
            "antigravity",
            validate=False,
            checkpoint_state=saved,
        )
        assert isinstance(provider, AntigravityProvider)
        assert provider._backend == "cth"
        await provider.close()

    def test_cth_error_suggestions_tailored_to_gateway(self) -> None:
        auth_hint = agy_mod._classify_cli_error_suggestion("401 unauthorized", backend="cth")
        assert "cth_service.sh" in auth_hint

        model_hint = agy_mod._classify_cli_error_suggestion("unknown model foo", backend="cth")
        assert "CTH_AGY_MODELS" in model_hint

        effort_hint = agy_mod._classify_cli_error_suggestion("invalid effort", backend="cth")
        assert "xhigh" in effort_hint
