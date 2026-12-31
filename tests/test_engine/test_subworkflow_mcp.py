"""Tests for sub-workflow runtime.mcp_servers scoping and restoration."""

from __future__ import annotations

import asyncio
import textwrap
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

from conductor.config.loader import load_config
from conductor.engine.workflow import WorkflowEngine
from conductor.events import WorkflowEvent
from conductor.exceptions import ExecutionError, ProviderError
from conductor.providers.claude_agent_sdk import ClaudeAgentSdkProvider
from conductor.providers.copilot import CopilotProvider, SDKResponse
from conductor.providers.registry import ProviderRegistry


def _write_yaml(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(content), encoding="utf-8")
    return path


def test_subworkflow_mcp_servers_scoped_and_restored_on_lazy_registry(
    tmp_path: Path,
) -> None:
    """Child sub-workflow gets its runtime.mcp_servers even on a lazy ProviderRegistry,
    and subsequent parent/sibling agents see clean `{}` MCP servers afterward."""
    _write_yaml(
        tmp_path / "phases" / "spec-gen.yaml",
        """\
        workflow:
          name: sub-spec-gen
          entry_point: discover
          runtime:
            provider: copilot
            mcp_servers:
              Co-Design:
                type: http
                url: "https://example.invalid/mcp"
                headers:
                  Authorization: "Bearer test-token"
                tools:
                  - codesign-ask-specs-and-wikis
          limits:
            max_iterations: 5
        agents:
          - name: discover
            prompt: "Discover sources"
            output:
              state: { type: string }
            routes:
              - to: "$end"
        output:
          state: "{{ discover.output.state }}"
        """,
    )

    parent_path = _write_yaml(
        tmp_path / "pipeline.yaml",
        """\
        workflow:
          name: root-pipeline
          entry_point: spec_gen
          runtime:
            provider: copilot
          limits:
            max_iterations: 10
        agents:
          - name: spec_gen
            type: workflow
            workflow: ./phases/spec-gen.yaml
            routes:
              - to: clean_specify
          - name: clean_specify
            prompt: "Clean-room specify without MCP"
            output:
              state: { type: string }
            routes:
              - to: "$end"
        output:
          spec_state: "{{ spec_gen.output.state }}"
          specify_state: "{{ clean_specify.output.state }}"
        """,
    )

    seen_mcp: dict[str, dict[str, Any]] = {}
    provider_ref: list[CopilotProvider] = []

    def handler(agent: Any, prompt: str, context: dict[str, Any]) -> dict[str, Any]:
        seen_mcp[agent.name] = provider_ref[0].get_mcp_servers()
        return {"state": f"ok:{agent.name}"}

    async def fake_create_provider(*args: Any, **kwargs: Any) -> CopilotProvider:
        prov = CopilotProvider(mock_handler=handler, mcp_servers=kwargs.get("mcp_servers"))
        provider_ref.append(prov)
        return prov

    config = load_config(parent_path)

    async def _run() -> dict[str, Any]:
        with mock.patch("conductor.providers.registry.create_provider", fake_create_provider):
            async with ProviderRegistry(config, mcp_servers=None) as registry:
                assert registry.get_active_providers() == {}
                engine = WorkflowEngine(config, registry=registry, workflow_path=parent_path)
                return await engine.run({})

    result = asyncio.run(_run())

    assert result == {"spec_state": "ok:discover", "specify_state": "ok:clean_specify"}
    assert "Co-Design" in seen_mcp["discover"]
    assert seen_mcp["discover"]["Co-Design"]["tools"] == ["codesign-ask-specs-and-wikis"]
    # Clean-room specify step saw ZERO MCP servers!
    assert seen_mcp["clean_specify"] == {}


def test_subworkflow_mcp_servers_restored_on_error(tmp_path: Path) -> None:
    """Parent MCP servers are restored even when the child sub-workflow raises."""
    _write_yaml(
        tmp_path / "child.yaml",
        """\
        workflow:
          name: failing-child
          entry_point: boom
          runtime:
            provider: copilot
            mcp_servers:
              Extra:
                type: stdio
                command: echo
          limits:
            max_iterations: 5
        agents:
          - name: boom
            prompt: "Fail"
            routes:
              - to: "$end"
        output:
          out: "x"
        """,
    )
    parent_path = _write_yaml(
        tmp_path / "parent.yaml",
        """\
        workflow:
          name: parent
          entry_point: run_child
          runtime:
            provider: copilot
          limits:
            max_iterations: 5
        agents:
          - name: run_child
            type: workflow
            workflow: ./child.yaml
            routes:
              - to: "$end"
        output:
          out: "done"
        """,
    )

    def failing_handler(agent: Any, prompt: str, context: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("boom inside child")

    provider = CopilotProvider(
        mock_handler=failing_handler,
        mcp_servers={"ParentMCP": {"type": "stdio", "command": "true"}},
    )
    config = load_config(parent_path)
    engine = WorkflowEngine(config, provider=provider, workflow_path=parent_path)
    with pytest.raises(Exception, match="boom inside child"):
        asyncio.run(engine.run({}))

    assert list(provider.get_mcp_servers().keys()) == ["ParentMCP"]


@pytest.fixture
def setup_child_workflow(tmp_path: Path) -> Path:
    """Write a parent and a child that declares both skills and MCP servers."""
    _write_yaml(
        tmp_path / "child.yaml",
        """\
        workflow:
          name: child
          entry_point: inner
          runtime:
            skill_directories: [child-skills]
            mcp_servers:
              Extra: {type: stdio, command: echo}
        agents:
          - {name: inner, prompt: Echo}
        output:
          out: done
        """,
    )
    return _write_yaml(
        tmp_path / "parent.yaml",
        """\
        workflow:
          name: parent
          entry_point: run_child
        agents:
          - {name: run_child, type: workflow, workflow: ./child.yaml}
        output:
          out: done
        """,
    )


@pytest.mark.parametrize(
    "entry_point", ["_execute_subworkflow", "_execute_subworkflow_with_inputs"]
)
@pytest.mark.parametrize("failure", ["resolution_error", "resolution_cancel", "run_cancel"])
async def test_subworkflow_setup_rolls_back_on_error_or_cancellation(
    setup_child_workflow: Path, entry_point: str, failure: str
) -> None:
    config = load_config(setup_child_workflow)
    agent = config.agents[0]
    parent_servers = {"Parent": {"type": "stdio", "command": "true"}}
    parent_skills = [str(setup_child_workflow.parent / "parent-skills")]
    provider = CopilotProvider(
        mock_handler=lambda *_: {}, mcp_servers=parent_servers, skill_directories=parent_skills
    )
    entered = asyncio.Event()
    blocked = asyncio.Event()

    async def resolve(*args: Any) -> dict[str, Any]:
        if failure == "resolution_error":
            raise RuntimeError("could not resolve MCP servers")
        if failure == "resolution_cancel":
            entered.set()
            await blocked.wait()
        return {"Extra": {"type": "stdio", "command": "echo"}}

    async def run_child(*args: Any) -> None:
        assert set(provider.get_mcp_servers()) == {"Parent", "Extra"}
        assert provider.get_skill_directories() == [
            *parent_skills,
            str(setup_child_workflow.parent / "child-skills"),
        ]
        entered.set()
        await blocked.wait()

    with (
        mock.patch("conductor.cli.run._build_mcp_servers", side_effect=resolve),
        mock.patch("conductor.providers.registry.create_provider", return_value=provider),
        mock.patch.object(WorkflowEngine, "_run_child_engine", side_effect=run_child),
    ):
        async with ProviderRegistry(config, mcp_servers=parent_servers) as registry:
            assert await registry.get_provider(agent) is provider
            engine = WorkflowEngine(config, registry=registry, workflow_path=setup_child_workflow)
            execute = getattr(engine, entry_point)
            if failure == "resolution_error":
                with pytest.raises(RuntimeError, match="could not resolve MCP servers"):
                    await execute(agent, {})
            else:

                async def run_and_check_cleanup() -> None:
                    try:
                        await execute(agent, {})
                    finally:
                        assert registry.get_mcp_servers() == parent_servers
                        assert provider.get_mcp_servers() == parent_servers
                        assert provider.get_skill_directories() == parent_skills

                task = asyncio.create_task(run_and_check_cleanup())
                try:
                    await asyncio.wait_for(entered.wait(), timeout=5)
                finally:
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task

            assert registry.get_mcp_servers() == parent_servers
            assert provider.get_mcp_servers() == parent_servers
            assert provider.get_skill_directories() == parent_skills


@pytest.mark.parametrize(
    "entry_point", ["_execute_subworkflow", "_execute_subworkflow_with_inputs"]
)
@pytest.mark.parametrize("provider_mode", ["cached", "lazy", "single"])
async def test_subworkflow_rejects_unsupported_effective_mcp_provider(
    setup_child_workflow: Path, entry_point: str, provider_mode: str
) -> None:
    # The child YAML defaults to Copilot, but execution inherits the parent provider.
    parent_text = setup_child_workflow.read_text(encoding="utf-8")
    setup_child_workflow.write_text(
        parent_text.replace(
            "  entry_point: run_child",
            "  entry_point: run_child\n  runtime:\n    provider: claude-agent-sdk",
        ),
        encoding="utf-8",
    )
    config = load_config(setup_child_workflow)
    agent = config.agents[0]
    # Bypass the optional SDK; validate that the provider is never invoked.
    provider = ClaudeAgentSdkProvider.__new__(ClaudeAgentSdkProvider)
    provider._session_ids = {}  # read when the failure checkpoint is saved
    async with ProviderRegistry(config) as registry:
        with (
            mock.patch(
                "conductor.providers.registry.create_provider", return_value=provider
            ) as create,
            mock.patch.object(provider, "execute", new_callable=mock.AsyncMock) as execute,
        ):
            if provider_mode == "cached":
                assert await registry.get_provider(agent) is provider
            engine = WorkflowEngine(
                config,
                provider=provider if provider_mode == "single" else None,
                registry=None if provider_mode == "single" else registry,
                workflow_path=setup_child_workflow,
            )
            with pytest.raises(ProviderError, match="does not support workflow MCP servers"):
                await getattr(engine, entry_point)(agent, {})
            execute.assert_not_awaited()
            assert create.await_count == (1 if provider_mode == "cached" else 0)


async def test_subworkflow_mcp_allows_supported_agent_override(setup_child_workflow: Path) -> None:
    child_path = setup_child_workflow.with_name("child.yaml")
    child_text = child_path.read_text(encoding="utf-8")
    child_path.write_text(child_text.replace("prompt: Echo", "prompt: Echo, provider: copilot"))
    copilot = CopilotProvider(mock_handler=lambda *_: {})
    sdk_provider = ClaudeAgentSdkProvider.__new__(ClaudeAgentSdkProvider)
    parent_text = setup_child_workflow.read_text(encoding="utf-8")
    setup_child_workflow.write_text(
        parent_text.replace(
            "  entry_point: run_child",
            "  entry_point: run_child\n  runtime:\n    provider: claude-agent-sdk",
        ),
        encoding="utf-8",
    )
    config = load_config(setup_child_workflow)
    with mock.patch(
        "conductor.providers.registry.create_provider", side_effect=[sdk_provider, copilot]
    ):
        async with ProviderRegistry(config) as registry:
            assert await registry.get_provider(config.agents[0]) is sdk_provider
            engine = WorkflowEngine(config, registry=registry, workflow_path=setup_child_workflow)
            assert await engine.run({}) == {"out": "done"}


@pytest.mark.parametrize("provider_mode", ["cached", "lazy", "single"])
async def test_overlapping_for_each_children_keep_distinct_mcp_settings(
    tmp_path: Path, provider_mode: str
) -> None:
    _write_yaml(
        tmp_path / "child.yaml",
        """\
        workflow:
          name: child
          entry_point: inner
          runtime:
            mcp_servers:
              Extra: {type: http, url: "https://example.invalid/mcp"}
        agents:
          - {name: inner, prompt: "{{ workflow.input.item }}"}
        output:
          out: done
        """,
    )
    parent_path = _write_yaml(
        tmp_path / "parent.yaml",
        """\
        workflow:
          name: parent
          entry_point: batch
        agents:
          - {name: clean, prompt: clean}
        for_each:
          - name: batch
            type: for_each
            source: workflow.input.items
            as: item
            max_concurrent: 2
            agent:
              name: run_child
              type: workflow
              workflow: ./child.yaml
              input_mapping:
                item: "{{ item }}"
            routes:
              - to: clean
        output:
          out: done
        """,
    )
    config = load_config(parent_path)
    parent_servers = {"Parent": {"type": "stdio", "command": "true"}}
    second_started = asyncio.Event()
    first_left_scope = asyncio.Event()
    first_can_finish = asyncio.Event()
    captured: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    tokens = iter(["test-token-a", "test-token-b"])

    async def resolve(*args: Any) -> dict[str, Any]:
        return {
            "Extra": {
                "type": "http",
                "url": "https://example.invalid/mcp",
                "headers": {"Authorization": f"Bearer {next(tokens)}"},
            },
        }

    async def create_session(**kwargs: Any) -> Any:
        return mock.Mock(mcp_servers=kwargs.get("mcp_servers"), disconnect=mock.AsyncMock())

    async def send(session: Any, prompt: str, *args: Any, **kwargs: Any) -> SDKResponse:
        if prompt == "first":
            await first_can_finish.wait()
        elif prompt == "second":
            second_started.set()
            await first_left_scope.wait()
        captured[prompt] = (session.mcp_servers, provider.get_mcp_servers())
        return SDKResponse(content="{}")

    def emit(event: WorkflowEvent) -> None:
        if event.type == "subworkflow_completed" and event.data.get("item_key") == "0":
            first_left_scope.set()

    provider = CopilotProvider(mock_handler=lambda *_: {}, mcp_servers=parent_servers)
    provider._mock_handler = None
    provider._client = mock.Mock(create_session=create_session, stop=mock.AsyncMock())
    provider._started = True
    async with ProviderRegistry(config, mcp_servers=parent_servers) as registry:
        with (
            mock.patch("conductor.cli.run._build_mcp_servers", side_effect=resolve),
            mock.patch(
                "conductor.providers.registry.create_provider", return_value=provider
            ) as create,
            mock.patch.object(provider, "_send_and_wait", side_effect=send),
        ):
            if provider_mode == "cached":
                assert await registry.get_provider(config.agents[0]) is provider
            engine = WorkflowEngine(
                config,
                provider=provider if provider_mode == "single" else None,
                registry=None if provider_mode == "single" else registry,
                workflow_path=parent_path,
                event_emitter=mock.Mock(emit=emit),
            )
            async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
                task = tasks.create_task(engine.run({"items": ["first", "second"]}))
                await second_started.wait()
                assert registry.get_mcp_servers() == parent_servers
                assert provider.get_mcp_servers() == parent_servers
                first_can_finish.set()
            assert task.result() == {"out": "done"}
            assert create.await_count == (0 if provider_mode == "single" else 1)

    assert captured["clean"] == (parent_servers, parent_servers)
    assert provider.get_mcp_servers() == parent_servers
    auth_headers = set()
    for item in ("first", "second"):
        session_servers, active_servers = captured[item]
        assert session_servers == active_servers
        assert session_servers["Parent"] == parent_servers["Parent"]
        auth_headers.add(session_servers["Extra"]["headers"]["Authorization"])
    assert auth_headers == {"Bearer test-token-a", "Bearer test-token-b"}


async def test_resume_distinguishes_nested_children_and_duplicate_iteration_keys(
    tmp_path: Path,
) -> None:
    _write_yaml(
        tmp_path / "leaf.yaml",
        """\
        workflow: {name: leaf, entry_point: inner}
        agents:
          - name: inner
            prompt: "{{ workflow.input.item }}:{{ workflow.input.side }}"
        output: {out: done}
        """,
    )
    _write_yaml(
        tmp_path / "child.yaml",
        """\
        workflow: {name: child, entry_point: left}
        agents:
          - name: left
            type: workflow
            workflow: ./leaf.yaml
            input_mapping: {item: "{{ workflow.input.item }}", side: left}
            routes: [{to: right}]
          - name: right
            type: workflow
            workflow: ./leaf.yaml
            input_mapping: {item: "{{ workflow.input.item }}", side: right}
        output: {out: done}
        """,
    )
    parent_path = _write_yaml(
        tmp_path / "parent.yaml",
        """\
        workflow: {name: parent, entry_point: batch}
        agents:
          - {name: inner, prompt: root}
        for_each:
          - name: batch
            type: for_each
            source: workflow.input.items
            key_by: id
            as: item
            max_concurrent: 2
            agent:
              name: run_child
              type: workflow
              workflow: ./child.yaml
              input_mapping: {item: "{{ item.label }}"}
            routes: [{to: inner}]
        output: {out: done}
        """,
    )
    config = load_config(parent_path)
    inputs = {"items": [{"id": "duplicate", "label": label} for label in ("first", "second")]}
    sent: dict[str, str] = {}

    async def send(session: Any, prompt: str, *args: Any, **kwargs: Any) -> SDKResponse:
        sent[prompt] = session.session_id
        return SDKResponse(content="{}")

    initial = CopilotProvider()
    initial._client = mock.AsyncMock()
    initial._client.create_session.side_effect = [
        mock.AsyncMock(session_id=f"session-{i}") for i in range(5)
    ]
    initial._started = True
    engine = WorkflowEngine(config, provider=initial, workflow_path=parent_path)
    with mock.patch.object(initial, "_send_and_wait", side_effect=send):
        await engine.run(inputs)
    assert sent.keys() == {"first:left", "first:right", "second:left", "second:right", "root"}
    assert len(set(sent.values())) == 5
    original = sent.copy()
    sent.clear()

    restored = CopilotProvider()
    restored._client = mock.AsyncMock()
    restored._client.resume_session.side_effect = lambda sid, **_: mock.AsyncMock(session_id=sid)
    restored._started = True
    restored.set_resume_session_ids(initial.get_session_ids())
    resumed_engine = WorkflowEngine(config, provider=restored, workflow_path=parent_path)
    resumed_engine.context.set_workflow_inputs(inputs)
    with mock.patch.object(restored, "_send_and_wait", side_effect=send):
        await resumed_engine.resume("batch")

    restored._client.create_session.assert_not_awaited()
    assert sent == original


@pytest.mark.parametrize("group_type", ["parallel", "for_each"])
async def test_fail_fast_drains_siblings_before_mcp_scope_closes(
    tmp_path: Path, group_type: str
) -> None:
    group_config = {
        "parallel": """\
        agents:
          - {name: fail, prompt: fail}
          - {name: survivor, prompt: survivor}
        parallel:
          - {name: batch, agents: [fail, survivor], failure_mode: fail_fast}
        """,
        "for_each": """\
        agents: []
        for_each:
          - name: batch
            type: for_each
            source: workflow.input.items
            as: item
            max_concurrent: 2
            failure_mode: fail_fast
            agent: {name: worker, prompt: "{{ item }}"}
        """,
    }
    config = load_config(
        _write_yaml(
            tmp_path / "child.yaml",
            "workflow: {name: child, entry_point: batch}\noutput: {out: done}\n"
            + textwrap.dedent(group_config[group_type]),
        )
    )
    provider = CopilotProvider(mock_handler=lambda *_: {})
    engine = WorkflowEngine(config, provider=provider)
    started = asyncio.Event()
    cancelled = asyncio.Event()
    closed_after_cancellation: list[bool] = []
    survivor_tasks = []

    async def close() -> None:
        closed_after_cancellation.append(cancelled.is_set())

    async def execute(agent: Any, context: Any, rendered_prompt: str, **kwargs: Any) -> None:
        if rendered_prompt == "fail":
            await started.wait()
            raise RuntimeError("batch failure")
        assert rendered_prompt == "survivor"
        survivor_tasks.append(asyncio.current_task())
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            cancelled.set()

    try:
        async with asyncio.timeout(5), provider.mcp_scopes.override({"Extra": {}}):
            scope = provider.mcp_scopes.current
            assert scope is not None
            scope.cleanup.push_async_callback(close)
            with (
                mock.patch.object(provider, "execute", side_effect=execute),
                pytest.raises(ExecutionError, match=r"failed \(fail_fast mode\).*batch failure"),
            ):
                await engine.run({"items": ["fail", "survivor"]})
        assert closed_after_cancellation == [True]
    finally:
        for task in survivor_tasks:
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("group_type", ["parallel", "for_each"])
async def test_external_cancellation_drains_group_cleanup_without_re_cancelling(
    tmp_path: Path, group_type: str
) -> None:
    group_config = {
        "parallel": """\
        agents:
          - {name: fast, prompt: fast}
          - {name: slow, prompt: slow}
        parallel:
          - {name: batch, agents: [fast, slow], failure_mode: fail_fast}
        """,
        "for_each": """\
        agents: []
        for_each:
          - name: batch
            type: for_each
            source: workflow.input.items
            as: item
            max_concurrent: 2
            failure_mode: fail_fast
            agent: {name: worker, prompt: "{{ item }}"}
        """,
    }
    config = load_config(
        _write_yaml(
            tmp_path / "child.yaml",
            "workflow: {name: child, entry_point: batch}\noutput: {out: done}\n"
            + textwrap.dedent(group_config[group_type]),
        )
    )
    provider = CopilotProvider(mock_handler=lambda *_: {})
    engine = WorkflowEngine(config, provider=provider)
    both_started = asyncio.Event()
    slow_in_cleanup = asyncio.Event()
    started_members: set[str] = set()
    completed_cleanups: list[str] = []
    cancelling_counts: dict[str, int] = {}
    scope_closed_snapshot: list[list[str]] = []

    async def close_scope() -> None:
        scope_closed_snapshot.append(list(completed_cleanups))

    async def execute(agent: Any, context: Any, rendered_prompt: str, **kwargs: Any) -> None:
        started_members.add(rendered_prompt)
        if len(started_members) == 2:
            both_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            current = asyncio.current_task()
            assert current is not None
            cancelling_counts[rendered_prompt] = current.cancelling()
            if rendered_prompt == "slow":
                slow_in_cleanup.set()
                await asyncio.sleep(0.25)
            completed_cleanups.append(rendered_prompt)

    async def run_under_scope() -> None:
        async with provider.mcp_scopes.override({"Extra": {}}):
            scope = provider.mcp_scopes.current
            assert scope is not None
            scope.cleanup.push_async_callback(close_scope)
            with mock.patch.object(provider, "execute", side_effect=execute):
                await engine.run({"items": ["fast", "slow"]})

    run_task = asyncio.create_task(run_under_scope())
    async with asyncio.timeout(5):
        await both_started.wait()
        run_task.cancel()
        await slow_in_cleanup.wait()
        # Repeat external cancellation during drain must not interrupt slow cleanup.
        await asyncio.sleep(0.05)
        run_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run_task

    assert set(completed_cleanups) == {"fast", "slow"}
    assert cancelling_counts == {"fast": 1, "slow": 1}
    assert len(scope_closed_snapshot) == 1
    assert set(scope_closed_snapshot[0]) == {"fast", "slow"}
