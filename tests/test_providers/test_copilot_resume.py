"""Unit tests for Copilot session resume functionality.

Tests cover:
- Session ID tracking during agent execution
- Session resume with stored session IDs
- Graceful fallback when resume_session fails
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from conductor.config.schema import AgentDef
from conductor.exceptions import ValidationError
from conductor.executor.agent import AgentExecutor
from conductor.providers.copilot import CopilotProvider, SDKResponse


def _make_agent(name: str = "test_agent", *, excluded_tools: list[str] | None = None) -> AgentDef:
    """Create a minimal AgentDef for testing."""
    return AgentDef(
        name=name,
        model="gpt-4o",
        prompt="Test prompt",
        excluded_tools=excluded_tools or [],
    )


async def _saved_session(agent: AgentDef, session_id: str) -> dict[str, str]:
    provider = CopilotProvider()
    provider._client = AsyncMock(
        create_session=AsyncMock(return_value=AsyncMock(session_id=session_id))
    )
    provider._started = True
    with patch.object(provider, "_send_and_wait", return_value=SDKResponse(content="{}")):
        await provider.execute(agent, {}, "Start")
    return provider.get_session_ids()


# ---------------------------------------------------------------------------
# E5-T5: Session ID tracking
# ---------------------------------------------------------------------------


class TestSessionIdTracking:
    """Verify that session IDs are captured after create_session()."""

    def test_initial_session_ids_empty(self) -> None:
        """New provider starts with no tracked session IDs."""
        provider = CopilotProvider(mock_handler=lambda a, p, c: {"r": 1})
        assert provider.get_session_ids() == {}

    @pytest.mark.asyncio
    async def test_session_id_tracked_after_sdk_call(self) -> None:
        """After executing via the real SDK path, session ID is stored."""
        known_sid = "sess-abc-123"

        # Build a fake session object returned by create_session
        mock_session = AsyncMock()
        mock_session.session_id = known_sid
        mock_session.disconnect = AsyncMock()

        # The on() callback must trigger session.idle so _send_and_wait resolves
        def _fake_on(callback: Any) -> None:
            mock_session._callback = callback

        mock_session.on = _fake_on

        async def _fake_send(msg: Any) -> None:
            # Simulate immediate idle
            evt = MagicMock()
            evt.type = MagicMock()
            evt.type.value = "session.idle"
            mock_session._callback(evt)

        mock_session.send = _fake_send

        # Build a fake client
        mock_client = AsyncMock()
        mock_client.create_session = AsyncMock(return_value=mock_session)
        mock_client.start = AsyncMock()

        provider = CopilotProvider()
        provider._client = mock_client
        provider._started = True

        agent = _make_agent("researcher")

        # Patch verbose helpers to no-op
        with (
            patch("conductor.providers.copilot.CopilotProvider._log_event_verbose"),
            patch("conductor.cli.app.is_verbose", return_value=False),
            patch("conductor.cli.app.is_full", return_value=False),
        ):
            await provider.execute(agent, {}, "Do research")

        ids = provider.get_session_ids()
        assert ids["researcher"] == known_sid

    @pytest.mark.asyncio
    async def test_session_id_tracked_per_agent(self) -> None:
        """Multiple agents each get their own session ID tracked."""

        def mock_handler(agent: AgentDef, prompt: str, context: dict[str, Any]) -> dict[str, Any]:
            return {"result": "ok"}

        # Mock handler path doesn't go through create_session, so session IDs
        # won't be tracked.  Verify that get_session_ids reflects only SDK calls.
        provider = CopilotProvider(mock_handler=mock_handler)
        await provider.execute(_make_agent("a1"), {}, "p1")
        await provider.execute(_make_agent("a2"), {}, "p2")

        # Mock handler bypasses SDK, so no session IDs captured
        assert provider.get_session_ids() == {}

    def test_get_session_ids_returns_copy(self) -> None:
        """Returned dict is a copy; mutations don't affect provider state."""
        provider = CopilotProvider(mock_handler=lambda a, p, c: {})
        provider._session_ids["x"] = "y"
        ids = provider.get_session_ids()
        ids["z"] = "w"
        assert "z" not in provider._session_ids


# ---------------------------------------------------------------------------
# E5-T6: Session resume fallback
# ---------------------------------------------------------------------------


class TestSessionResumeFallback:
    """Verify resume_session is attempted and falls back on failure."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("explicit_working_dir", [True, False])
    async def test_resume_session_applies_changed_working_directory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, explicit_working_dir: bool
    ) -> None:
        """Checkpoint resume uses the current directory rather than the saved one."""
        old_dir = tmp_path / "old-checkout"
        new_dir = tmp_path / "new-checkout"
        old_dir.mkdir()
        new_dir.mkdir()
        monkeypatch.chdir(old_dir)

        mock_session = AsyncMock()
        mock_session.session_id = "saved-session"
        mock_client = AsyncMock()
        mock_client.create_session.return_value = mock_session
        mock_client.resume_session.return_value = mock_session

        provider = CopilotProvider()
        provider._client = mock_client
        provider._started = True
        agent = _make_agent("researcher")
        if explicit_working_dir:
            agent = agent.model_copy(update={"working_dir": "{{ workflow.input.vp_root }}"})

        with patch.object(
            CopilotProvider,
            "_send_and_wait",
            new_callable=AsyncMock,
            return_value=SDKResponse(content='{"result": "ok"}'),
        ):
            await AgentExecutor(provider).execute(
                agent,
                {"workflow": {"input": {"vp_root": str(old_dir)}}},
            )
            assert mock_client.create_session.call_args.kwargs["working_directory"] == str(old_dir)

            resumed_provider = CopilotProvider()
            resumed_provider._client = mock_client
            resumed_provider._started = True
            resumed_provider.set_resume_session_ids(provider.get_session_ids())
            if not explicit_working_dir:
                monkeypatch.chdir(new_dir)
            invocation_dir = Path.cwd()

            await AgentExecutor(resumed_provider).execute(
                agent,
                {"workflow": {"input": {"vp_root": str(new_dir)}}},
            )

        mock_client.resume_session.assert_awaited_once_with(
            "saved-session",
            on_permission_request=CopilotProvider._default_permission_handler,
            working_directory=str(new_dir),
        )
        mock_client.create_session.assert_awaited_once()
        assert resumed_provider.get_session_ids() == provider.get_session_ids()
        assert Path.cwd() == invocation_dir

    def test_set_resume_session_ids(self) -> None:
        """set_resume_session_ids stores the mapping."""
        provider = CopilotProvider(mock_handler=lambda a, p, c: {"r": 1})
        provider.set_resume_session_ids({"agent_a": "sid-1"})
        assert provider._resume_session_ids == {"agent_a": "sid-1"}

    @pytest.mark.asyncio
    async def test_resume_session_attempted_when_id_available(self) -> None:
        """When a stored session ID exists, resume_session is called first."""
        resumed_sid = "sess-old-123"

        mock_session = AsyncMock()
        mock_session.session_id = "sess-resumed"
        mock_session.disconnect = AsyncMock()

        def _fake_on(callback: Any) -> None:
            mock_session._callback = callback

        mock_session.on = _fake_on

        async def _fake_send(msg: Any) -> None:
            evt = MagicMock()
            evt.type = MagicMock()
            evt.type.value = "session.idle"
            mock_session._callback(evt)

        mock_session.send = _fake_send

        mock_client = AsyncMock()
        mock_client.resume_session = AsyncMock(return_value=mock_session)
        mock_client.create_session = AsyncMock()  # Should NOT be called

        provider = CopilotProvider()
        provider._client = mock_client
        provider._started = True
        agent = _make_agent("researcher", excluded_tools=["task"])
        provider.set_resume_session_ids(await _saved_session(agent, resumed_sid))

        with (
            patch("conductor.cli.app.is_verbose", return_value=False),
            patch("conductor.cli.app.is_full", return_value=False),
        ):
            await provider.execute(agent, {}, "Continue research")

        mock_client.resume_session.assert_called_once_with(
            resumed_sid,
            on_permission_request=CopilotProvider._default_permission_handler,
            working_directory=str(Path.cwd()),
            excluded_tools=["task"],
        )
        mock_client.create_session.assert_not_called()

    @pytest.mark.asyncio
    async def test_fallback_to_create_on_resume_runtime_error(self) -> None:
        """When resume_session raises RuntimeError, falls back to create_session."""
        mock_new_session = AsyncMock()
        mock_new_session.session_id = "sess-new"
        mock_new_session.disconnect = AsyncMock()

        def _fake_on(callback: Any) -> None:
            mock_new_session._callback = callback

        mock_new_session.on = _fake_on

        async def _fake_send(msg: Any) -> None:
            evt = MagicMock()
            evt.type = MagicMock()
            evt.type.value = "session.idle"
            mock_new_session._callback(evt)

        mock_new_session.send = _fake_send

        mock_client = AsyncMock()
        mock_client.resume_session = AsyncMock(side_effect=RuntimeError("Session not found"))
        mock_client.create_session = AsyncMock(return_value=mock_new_session)

        provider = CopilotProvider()
        provider._client = mock_client
        provider._started = True
        provider.set_resume_session_ids(
            await _saved_session(_make_agent("researcher"), "stale-sid")
        )

        agent = _make_agent("researcher")

        with (
            patch("conductor.cli.app.is_verbose", return_value=False),
            patch("conductor.cli.app.is_full", return_value=False),
        ):
            await provider.execute(agent, {}, "Continue research")

        mock_client.resume_session.assert_called_once_with(
            "stale-sid",
            on_permission_request=CopilotProvider._default_permission_handler,
            working_directory=str(Path.cwd()),
        )
        mock_client.create_session.assert_called_once()
        # Session ID should now reflect the new session
        assert provider.get_session_ids()["researcher"] == "sess-new"

    @pytest.mark.asyncio
    async def test_fallback_to_create_on_generic_exception(self) -> None:
        """When resume_session raises a generic Exception, falls back gracefully."""
        mock_new_session = AsyncMock()
        mock_new_session.session_id = "sess-fallback"
        mock_new_session.disconnect = AsyncMock()

        def _fake_on(callback: Any) -> None:
            mock_new_session._callback = callback

        mock_new_session.on = _fake_on

        async def _fake_send(msg: Any) -> None:
            evt = MagicMock()
            evt.type = MagicMock()
            evt.type.value = "session.idle"
            mock_new_session._callback(evt)

        mock_new_session.send = _fake_send

        mock_client = AsyncMock()
        mock_client.resume_session = AsyncMock(side_effect=Exception("Network error"))
        mock_client.create_session = AsyncMock(return_value=mock_new_session)

        provider = CopilotProvider()
        provider._client = mock_client
        provider._started = True
        provider.set_resume_session_ids(await _saved_session(_make_agent("researcher"), "dead-sid"))

        agent = _make_agent("researcher")

        with (
            patch("conductor.cli.app.is_verbose", return_value=False),
            patch("conductor.cli.app.is_full", return_value=False),
        ):
            await provider.execute(agent, {}, "Continue")

        mock_client.resume_session.assert_called_once()
        mock_client.create_session.assert_called_once()

    @pytest.mark.asyncio
    async def test_fallback_logs_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        """Fallback on resume failure logs a warning."""
        mock_new_session = AsyncMock()
        mock_new_session.session_id = "sess-new"
        mock_new_session.disconnect = AsyncMock()

        def _fake_on(callback: Any) -> None:
            mock_new_session._callback = callback

        mock_new_session.on = _fake_on

        async def _fake_send(msg: Any) -> None:
            evt = MagicMock()
            evt.type = MagicMock()
            evt.type.value = "session.idle"
            mock_new_session._callback(evt)

        mock_new_session.send = _fake_send

        mock_client = AsyncMock()
        mock_client.resume_session = AsyncMock(side_effect=RuntimeError("Session expired"))
        mock_client.create_session = AsyncMock(return_value=mock_new_session)

        provider = CopilotProvider()
        provider._client = mock_client
        provider._started = True
        provider.set_resume_session_ids(await _saved_session(_make_agent("agent1"), "expired-sid"))

        agent = _make_agent("agent1")

        with (
            caplog.at_level(logging.WARNING, logger="conductor.providers.copilot"),
            patch("conductor.cli.app.is_verbose", return_value=False),
            patch("conductor.cli.app.is_full", return_value=False),
        ):
            await provider.execute(agent, {}, "Do task")

        assert any("Could not resume session" in r.message for r in caplog.records)
        assert any("Falling back to new session" in r.message for r in caplog.records)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("saved_name", ["other_agent", "researcher"])
    async def test_no_resume_when_no_compatible_stored_id(
        self, saved_name: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A missing or unverified session ID requires a fresh session."""
        mock_session = AsyncMock()
        mock_session.session_id = "sess-brand-new"
        mock_session.disconnect = AsyncMock()

        def _fake_on(callback: Any) -> None:
            mock_session._callback = callback

        mock_session.on = _fake_on

        async def _fake_send(msg: Any) -> None:
            evt = MagicMock()
            evt.type = MagicMock()
            evt.type.value = "session.idle"
            mock_session._callback(evt)

        mock_session.send = _fake_send

        mock_client = AsyncMock()
        mock_client.resume_session = AsyncMock()
        mock_client.create_session = AsyncMock(return_value=mock_session)

        provider = CopilotProvider()
        provider._client = mock_client
        provider._started = True
        # Even a same-name ID from an old checkpoint has no scope fingerprint.
        provider.set_resume_session_ids({saved_name: "some-sid"})

        agent = _make_agent("researcher")

        with (
            caplog.at_level(logging.WARNING, logger="conductor.providers.copilot"),
            patch("conductor.cli.app.is_verbose", return_value=False),
            patch("conductor.cli.app.is_full", return_value=False),
        ):
            await provider.execute(agent, {}, "Start fresh")

        mock_client.resume_session.assert_not_called()
        mock_client.create_session.assert_called_once()
        if saved_name == "researcher":
            assert any(
                "Skipping saved Copilot session some-sid" in r.message
                and "lacks MCP session fingerprint metadata" in r.message
                for r in caplog.records
            )
        else:
            assert not any("Skipping saved Copilot session" in r.message for r in caplog.records)

    @pytest.mark.asyncio
    async def test_no_resume_when_empty_resume_ids(self) -> None:
        """When resume_session_ids is empty, create_session is used directly."""
        mock_session = AsyncMock()
        mock_session.session_id = "sess-fresh"
        mock_session.disconnect = AsyncMock()

        def _fake_on(callback: Any) -> None:
            mock_session._callback = callback

        mock_session.on = _fake_on

        async def _fake_send(msg: Any) -> None:
            evt = MagicMock()
            evt.type = MagicMock()
            evt.type.value = "session.idle"
            mock_session._callback(evt)

        mock_session.send = _fake_send

        mock_client = AsyncMock()
        mock_client.resume_session = AsyncMock()
        mock_client.create_session = AsyncMock(return_value=mock_session)

        provider = CopilotProvider()
        provider._client = mock_client
        provider._started = True

        agent = _make_agent("agent1")

        with (
            patch("conductor.cli.app.is_verbose", return_value=False),
            patch("conductor.cli.app.is_full", return_value=False),
        ):
            await provider.execute(agent, {}, "Go")

        mock_client.resume_session.assert_not_called()
        mock_client.create_session.assert_called_once()


@pytest.mark.parametrize("resume", [False, True])
@pytest.mark.parametrize(
    "allowlist",
    [
        None,
        [],
        ["view"],
        ["files__read", "files__write", "search__lookup"],
        ["view", "files__read", "files__write", "search__lookup"],
    ],
)
async def test_copilot_sessions_enforce_scoped_mcp_tool_allowlists(
    resume: bool, allowlist: list[str] | None
) -> None:
    provider = CopilotProvider()
    session = AsyncMock(session_id="sess-mcp")
    client = AsyncMock()
    client.create_session.return_value = session
    client.resume_session.return_value = session
    provider._client = client
    provider._started = True
    agent = _make_agent(excluded_tools=["task"])

    servers = {
        "files": {"command": "files", "tools": ["read"]},
        "search": {"command": "search", "tools": ["*"]},
        "unused": {"command": "unused", "tools": ["*"]},
    }
    async with provider.mcp_scopes.override(servers):
        with patch.object(provider, "_send_and_wait", return_value=SDKResponse(content="{}")):
            if resume:
                await provider.execute(agent, {}, "Seed checkpoint", tools=allowlist)
                provider.set_resume_session_ids(provider.get_session_ids())
                client.reset_mock()
            await provider.execute(agent, {}, "Test scoped MCP tools", tools=allowlist)
        assert provider.get_mcp_servers() == {
            "files": {"command": "files", "tools": ["read"]},
            "search": {"command": "search", "tools": ["*"]},
            "unused": {"command": "unused", "tools": ["*"]},
        }

    if resume:
        kwargs = client.resume_session.call_args.kwargs
        client.create_session.assert_not_awaited()
    else:
        kwargs = client.create_session.call_args.kwargs
        client.resume_session.assert_not_awaited()
    assert kwargs["excluded_tools"] == ["task"]
    if allowlist is None:
        assert "available_tools" not in kwargs
        assert "disabled_mcp_servers" not in kwargs
        assert kwargs["mcp_servers"] == servers
    elif allowlist == []:
        assert kwargs["available_tools"] == []
        assert kwargs["disabled_mcp_servers"] == ["files", "search", "unused"]
        assert "mcp_servers" not in kwargs
    elif allowlist == ["view"]:
        assert kwargs["available_tools"] == ["view"]
        assert kwargs["disabled_mcp_servers"] == ["files", "search", "unused"]
        assert "mcp_servers" not in kwargs
    else:
        expected_tools = (
            ["view", "mcp:files-read", "mcp:search-lookup"]
            if "view" in allowlist
            else ["mcp:files-read", "mcp:search-lookup"]
        )
        assert kwargs["available_tools"] == expected_tools
        assert kwargs["disabled_mcp_servers"] == ["unused"]
        assert kwargs["mcp_servers"] == {
            "files": {"command": "files", "tools": ["read"]},
            "search": {"command": "search", "tools": ["lookup"]},
        }


async def test_resume_forwards_verified_child_mcp_override() -> None:
    remote = {"type": "http", "url": "https://example.invalid/mcp", "tools": ["*"]}
    parent = {**remote, "headers": {"Authorization": "Bearer old-token"}}
    child = {**remote, "headers": {"Authorization": "Bearer refreshed-token"}}
    provider = CopilotProvider(
        mcp_servers={"remote": parent, "shared": {"command": "shared", "tools": ["*"]}}
    )
    client = AsyncMock()
    session = AsyncMock(session_id="checkpoint-session")
    client.create_session.return_value = session
    client.resume_session.return_value = session
    provider._client = client
    provider._started = True
    agent = _make_agent()

    async with provider.mcp_scopes.override({"remote": child}):
        expected = provider.get_mcp_servers()
        with patch.object(provider, "_send_and_wait", return_value=SDKResponse(content="{}")):
            await provider.execute(agent, {}, "Seed checkpoint")
            provider.set_resume_session_ids(provider.get_session_ids())
            client.reset_mock()
            await provider.execute(agent, {}, "Resume child")

    client.resume_session.assert_awaited_once()
    assert client.resume_session.call_args.args == ("checkpoint-session",)
    resumed_servers = client.resume_session.call_args.kwargs["mcp_servers"]
    assert resumed_servers == expected
    assert resumed_servers["remote"]["headers"]["Authorization"] == "Bearer refreshed-token"
    assert provider.get_mcp_servers()["remote"] == parent
    assert provider.get_session_ids()[agent.name] == "checkpoint-session"
    client.create_session.assert_not_awaited()


async def test_resume_reuses_session_with_refreshed_oauth_headers_and_env_secrets(
    caplog: pytest.LogCaptureFixture,
) -> None:
    remote_base = {"type": "http", "url": "https://example.invalid/mcp", "tools": ["read"]}
    local_base = {"type": "stdio", "command": "local-mcp", "args": [], "tools": ["*"]}
    previous = {
        "remote": {**remote_base, "headers": {"Authorization": "Bearer previous-token"}},
        "local": {**local_base, "env": {"API_SECRET": "old-secret"}},
    }
    refreshed = {
        "remote": {**remote_base, "headers": {"Authorization": "Bearer refreshed-token"}},
        "local": {**local_base, "env": {"API_SECRET": "rotated-secret"}},
    }
    provider = CopilotProvider()
    client = AsyncMock()
    session = AsyncMock(session_id="saved-oauth-session")
    client.create_session.return_value = session
    client.resume_session.return_value = session
    provider._client = client
    provider._started = True
    agent = _make_agent()

    with (
        caplog.at_level(logging.WARNING, logger="conductor.providers.copilot"),
        patch.object(provider, "_send_and_wait", return_value=SDKResponse(content="{}")),
    ):
        async with provider.mcp_scopes.override(previous):
            await provider.execute(agent, {}, "Seed checkpoint")
        saved = provider.get_session_ids()
        assert "previous-token" not in repr(saved)
        assert "old-secret" not in repr(saved)
        provider.set_resume_session_ids(saved)
        client.reset_mock()
        async with provider.mcp_scopes.override(refreshed):
            await provider.execute(agent, {}, "Resume with refreshed credentials")

    client.resume_session.assert_awaited_once()
    assert client.resume_session.call_args.args == ("saved-oauth-session",)
    assert client.resume_session.call_args.kwargs["mcp_servers"] == refreshed
    client.create_session.assert_not_awaited()
    assert not any("Skipping saved Copilot session" in r.message for r in caplog.records)


@pytest.mark.parametrize("change", ["header-keys", "env-keys", "removed-server", "empty-allowlist"])
async def test_resume_creates_fresh_session_when_mcp_scope_changes(
    change: str, caplog: pytest.LogCaptureFixture
) -> None:
    remote = {"type": "http", "url": "https://example.invalid/mcp", "tools": ["read"]}
    local = {"type": "stdio", "command": "local-mcp", "args": [], "tools": ["*"]}
    previous = {
        "remote": {**remote, "headers": {"Authorization": "Bearer previous-token"}},
        "local": {**local, "env": {"API_SECRET": "old-secret"}},
    }
    changed_scope: dict[str, Any]
    if change == "header-keys":
        changed_scope = {
            **previous,
            "remote": {
                **remote,
                "headers": {"Authorization": "Bearer previous-token", "X-Tenant": "t1"},
            },
        }
    elif change == "env-keys":
        changed_scope = {
            **previous,
            "local": {**local, "env": {"API_SECRET": "old-secret", "EXTRA_KEY": "v1"}},
        }
    elif change == "removed-server":
        changed_scope = {}
    else:
        changed_scope = previous

    provider = CopilotProvider()
    client = AsyncMock()
    client.create_session.side_effect = [AsyncMock(session_id="old"), AsyncMock(session_id="new")]
    provider._client = client
    provider._started = True
    agent = _make_agent()

    with (
        caplog.at_level(logging.WARNING, logger="conductor.providers.copilot"),
        patch.object(provider, "_send_and_wait", return_value=SDKResponse(content="{}")),
    ):
        async with provider.mcp_scopes.override(previous):
            await provider.execute(agent, {}, "Seed checkpoint")
        saved = provider.get_session_ids()
        assert "previous-token" not in repr(saved)
        provider.set_resume_session_ids(saved)
        async with provider.mcp_scopes.override(changed_scope):
            await provider.execute(
                agent, {}, "Resume child", tools=[] if change == "empty-allowlist" else None
            )

    client.resume_session.assert_not_awaited()
    assert client.create_session.await_count == 2
    options = client.create_session.call_args.kwargs
    if change in ("header-keys", "env-keys"):
        assert options["mcp_servers"] == changed_scope
    else:
        assert "mcp_servers" not in options
    if change == "empty-allowlist":
        assert options["disabled_mcp_servers"] == ["remote", "local"]
    assert provider.get_session_ids()[agent.name] == "new"
    assert any(
        "Skipping saved Copilot session old" in r.message
        and "MCP or tool scope changed since checkpoint" in r.message
        for r in caplog.records
    )


def test_copilot_preserves_full_mcp_server_prefix() -> None:
    provider = CopilotProvider(
        mcp_servers={"project__data": {"command": "files", "tools": ["read__one"]}}
    )

    assert provider._mcp_session_options(["project__data__read__one"]) == {
        "mcp_servers": {"project__data": {"command": "files", "tools": ["read__one"]}},
        "available_tools": ["mcp:project__data-read__one"],
    }


@pytest.mark.parametrize(
    ("tools", "expected"),
    [
        (None, {}),
        ([], {"available_tools": []}),
        (["view", "grep", "view"], {"available_tools": ["view", "grep"]}),
    ],
)
def test_copilot_tool_allowlist_without_mcp_servers(
    tools: list[str] | None, expected: dict[str, Any]
) -> None:
    provider = CopilotProvider()
    assert provider._mcp_session_options(tools) == expected


@pytest.mark.parametrize(
    "server_names", [("project", "project__data"), ("project__data", "project")]
)
def test_copilot_rejects_ambiguous_mcp_server_prefix(server_names: tuple[str, str]) -> None:
    provider = CopilotProvider(
        mcp_servers={server: {"command": "files", "tools": ["*"]} for server in server_names}
    )

    with pytest.raises(ValidationError, match="Ambiguous MCP tool name.*project__data__read"):
        provider._mcp_session_options(["project__data__read"])
